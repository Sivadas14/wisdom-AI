"""Checks for the chat model settings in llm_shim (Claude Haiku 5.5 move).

No network: the Anthropic client is replaced with a fake that records the
request and returns a canned response.
"""
from types import SimpleNamespace

import pytest

from src import llm_shim
from src.llm_shim import AnthropicModel, Thread, human, assistant, system


class _FakeMessages:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.response


def _model(model_id, response):
    m = AnthropicModel(id=model_id, api_token="sk-ant-test")
    fake = _FakeMessages(response)
    m._client = SimpleNamespace(messages=fake)
    return m, fake


def _resp(*blocks, stop_reason="end_turn"):
    return SimpleNamespace(content=list(blocks), stop_reason=stop_reason, stop_details=None)


def _text(t):
    return SimpleNamespace(type="text", text=t)


def _thinking():
    return SimpleNamespace(type="thinking", thinking="", signature="sig")


def test_default_model_is_haiku_5_5(monkeypatch):
    # The shipped default, when ASAM_ANTHROPIC_MODEL is not set on the server.
    import importlib
    monkeypatch.delenv("ASAM_ANTHROPIC_MODEL", raising=False)
    mod = importlib.reload(llm_shim)
    assert mod._DEFAULT_MODEL == "claude-haiku-5-5"
    # OpenAI names used by older call sites map onto it.
    assert mod.AnthropicModel(id="gpt-4o", api_token="sk-ant-x").model_id == "claude-haiku-5-5"


async def test_haiku_5_5_sends_effort_and_thinking_room():
    m, fake = _model("claude-haiku-5-5", _resp(_thinking(), _text("Silence is the answer.")))
    out = await m.chat_async(Thread(system("Be kind."), human("Who am I?")), max_tokens=1500)
    sent = fake.calls[0]
    assert sent["model"] == "claude-haiku-5-5"
    assert sent["output_config"] == {"effort": llm_shim._EFFORT}
    assert sent["max_tokens"] == 1500 + llm_shim._THINKING_HEADROOM
    assert "temperature" not in sent and "thinking" not in sent
    # A thinking block before the text must not hide the answer.
    assert out.content == "Silence is the answer."


async def test_rollback_to_haiku_4_5_is_called_as_before():
    m, fake = _model("claude-haiku-4-5-20251001", _resp(_text("ok")))
    await m.chat_async(Thread(human("ping")), max_tokens=16)
    sent = fake.calls[0]
    assert sent["max_tokens"] == 16
    assert "output_config" not in sent


async def test_refusal_gives_a_gentle_reply():
    m, _ = _model("claude-haiku-5-5", _resp(stop_reason="refusal"))
    out = await m.chat_async(Thread(human("something off-topic")))
    assert out.content == llm_shim._REFUSAL_REPLY


async def test_thread_ending_with_assistant_gets_a_user_turn():
    m, fake = _model("claude-haiku-5-5", _resp(_text("continued")))
    await m.chat_async(Thread(human("Tell me a story"), assistant("Once upon")))
    msgs = fake.calls[0]["messages"]
    assert msgs[-1]["role"] == "user"
