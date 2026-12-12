"""
llm_shim.py — Replaces tuneapi (tt / ta / tu namespaces) entirely.
Deployed: 2026-08-13 — includes SimplerTimes and OpenAI→Anthropic model ID map.
Updated: 2026-12-12 — default chat model Claude Haiku 5.5, with effort and thinking room.

Uses only:
  - anthropic  (official SDK, direct API calls)
  - pydantic   (already a project dependency)
  - stdlib     (logging, json, uuid, time)

Drop-in: every file that did `from src.llm_shim import tt, ta, tu`
can now do `from src.llm_shim import tt, ta, tu` with zero other changes.
"""
from __future__ import annotations

import datetime
import json
import logging
import time
import uuid
from typing import Any, List, Optional, Union

import anthropic
from pydantic import BaseModel, Field

# ── Model to use ──────────────────────────────────────────────────────────────
# Overridable without a redeploy: not every Anthropic account has access to
# every model, and a wrong ID fails with a 404 that the chat path would
# otherwise swallow into a generic "something went wrong" for the seeker.
import os as _os

_DEFAULT_MODEL = _os.getenv("ASAM_ANTHROPIC_MODEL", "claude-haiku-5-5")

# How hard the model thinks before it answers. Claude Haiku 5.5 and the other
# current models take an effort level (low / medium / high / xhigh / max); the
# 4.x models reject it. "low" suits chat: it keeps answers fast and cheap, and
# can be raised without a redeploy by setting ASAM_ANTHROPIC_EFFORT.
_EFFORT = _os.getenv("ASAM_ANTHROPIC_EFFORT", "low").strip().lower()

# Current models think before they answer, and that thinking counts toward
# max_tokens. Callers size max_tokens for the answer alone (16 for a health
# ping, 1500 for a chat reply), so add room for the thinking on top. Unused
# room costs nothing.
_THINKING_HEADROOM = int(_os.getenv("ASAM_THINKING_HEADROOM", "2048"))

# Model families that take `output_config.effort` and think by default.
# Anything else (for example claude-haiku-4-5 set as a rollback) is called
# exactly as before.
_EFFORT_MODEL_PREFIXES = (
    "claude-haiku-5",
    "claude-sonnet-5",
    "claude-opus-5",
    "claude-fable-",
    "claude-mythos-",
)


def _uses_effort(model_id: str) -> bool:
    return (model_id or "").startswith(_EFFORT_MODEL_PREFIXES)


# Shown to the seeker when the model declines a request. A decline comes back
# as a normal response with stop_reason "refusal" and may carry no text.
_REFUSAL_REPLY = (
    "I'm not able to answer that here. Could you ask it in another way, "
    "perhaps from the side of Sri Ramana's teaching on self-inquiry?"
)


# ─────────────────────────────────────────────────────────────────────────────
# tu — utilities
# ─────────────────────────────────────────────────────────────────────────────

class _Logger:
    """Drop-in for tu.logger — delegates to stdlib logging."""
    def __init__(self, name: str = "app"):
        self._l = logging.getLogger(name)

    def info(self, msg, *a, **kw):      self._l.info(msg, *a, **kw)
    def warning(self, msg, *a, **kw):   self._l.warning(msg, *a, **kw)
    def error(self, msg, *a, **kw):     self._l.error(msg, *a, **kw)
    def debug(self, msg, *a, **kw):     self._l.debug(msg, *a, **kw)
    def exception(self, msg, *a, **kw): self._l.exception(msg, *a, **kw)


def _to_json(obj: Any, tight: bool = False) -> str:
    """tu.to_json replacement."""
    sep = (",", ":") if tight else (", ", ": ")
    return json.dumps(obj, separators=sep, ensure_ascii=False)


class _SimplerTimes:
    """Drop-in for tu.SimplerTimes — datetime utilities used throughout chat.py."""

    @staticmethod
    def get_now_human() -> str:
        """Human-readable current datetime, e.g. 'Thursday, 13 August 2026, 10:30 AM'."""
        return datetime.datetime.now().strftime("%A, %d %B %Y, %I:%M %p")

    @staticmethod
    def get_now_fp64() -> float:
        """Current time as a float (seconds since epoch) — used for timing."""
        return time.time()

    @staticmethod
    def get_now_datetime() -> datetime.datetime:
        """Current UTC datetime — used for DB timestamp columns."""
        return datetime.datetime.utcnow()


class _TU:
    logger = _Logger()
    SimplerTimes = _SimplerTimes

    @staticmethod
    def to_json(obj: Any, tight: bool = False) -> str:
        return _to_json(obj, tight)

    @staticmethod
    def folder(path: str) -> str:
        """tu.folder replacement — parent directory of a path (resolved)."""
        import os
        return os.path.dirname(os.path.abspath(path))

    @staticmethod
    def joinp(*parts) -> str:
        """tu.joinp replacement — os.path.join."""
        import os
        return os.path.join(*parts)

    @staticmethod
    def get_snowflake() -> str:
        """tu.get_snowflake replacement — a unique hex ID."""
        return uuid.uuid4().hex


# ─────────────────────────────────────────────────────────────────────────────
# tt — message/thread types + pydantic re-exports
# ─────────────────────────────────────────────────────────────────────────────

class Message:
    """Drop-in for tt.Message."""

    SYSTEM    = "system"
    HUMAN     = "user"
    GPT       = "assistant"

    # TuneAPI used "gpt"/"human" internally; normalise on construction.
    _ROLE_MAP = {
        "gpt": "assistant", "machine": "assistant", "assistant": "assistant",
        "human": "user",    "user": "user",
        "system": "system",
    }

    def __init__(self, value: str, role: str = "user"):
        self.role  = self._ROLE_MAP.get(role, role)
        self.value = value

    def to_dict(self) -> dict:
        return {"role": self.role, "content": self.value}

    def __repr__(self) -> str:
        return f"<{self.role}: {self.value[:60]}>"


def assistant(content: str) -> Message:
    return Message(content, "assistant")

def human(content: str) -> Message:
    return Message(content, "user")

def system(content: str) -> Message:
    return Message(content, "system")


class Thread:
    """Drop-in for tt.Thread — an ordered list of Messages."""

    def __init__(self, *messages: Message, id: Optional[str] = None, **kwargs):
        # TuneAPI's Thread carried metadata alongside the messages, and four
        # call sites still pass id=<conversation_id>. Rejecting it raised
        # "unexpected keyword argument 'id'" inside background jobs, which
        # surfaced to the user only as a meditation that never finished.
        # Unknown extras are absorbed for the same reason.
        self.chats: List[Message] = list(messages)
        self.id = id
        self.meta = kwargs

    def append(self, msg: Message) -> None:
        self.chats.append(msg)

    def __len__(self)         -> int:           return len(self.chats)
    def __iter__(self):                          return iter(self.chats)
    def __getitem__(self, idx):                  return self.chats[idx]

    def to_anthropic(self) -> tuple[str, List[dict]]:
        """Convert to (system_prompt, messages_list) for the Anthropic API."""
        system_parts: List[str] = []
        messages: List[dict]   = []

        for m in self.chats:
            if m.role == "system":
                system_parts.append(m.value)
                continue
            # Anthropic requires strictly alternating user/assistant turns.
            # Merge consecutive messages with the same role.
            if messages and messages[-1]["role"] == m.role:
                messages[-1]["content"] += "\n" + m.value
            else:
                messages.append({"role": m.role, "content": m.value})

        return "\n".join(system_parts), messages


class ModelInterface:
    """Drop-in for tt.ModelInterface."""
    async def chat_async(self, thread: Thread) -> "LLMResponse":
        raise NotImplementedError


def _compat_field(*args, **kwargs):
    """
    Compatibility wrapper for the old TuneAPI Field calling convention.

    TuneAPI called Field as:
      tt.F("description")               → required field
      tt.F("description", default)      → field with default

    Pydantic v2 Field() only accepts the default as the first positional arg.
    This shim detects the old signature (first arg is a str that looks like a
    description) and rewrites it to the correct pydantic v2 form.
    """
    if args and isinstance(args[0], str) and "description" not in kwargs:
        description = args[0]
        if len(args) > 1:
            # tt.F("description", default_value)
            return Field(args[1], description=description, **kwargs)
        else:
            # tt.F("description") — required field, no default
            return Field(description=description, **kwargs)
    # Normal pydantic v2 usage: Field(default, ...)
    return Field(*args, **kwargs)


class _TT:
    # Pydantic re-exports (wire.py uses tt.BM and tt.F)
    BM    = BaseModel
    F     = staticmethod(_compat_field)
    Field = staticmethod(_compat_field)

    # Message types
    Message       = Message
    Thread        = Thread
    ModelInterface = ModelInterface

    # Message builders
    assistant = staticmethod(assistant)
    human     = staticmethod(human)
    system    = staticmethod(system)


# ─────────────────────────────────────────────────────────────────────────────
# ta — LLM callers + SSE formatting
# ─────────────────────────────────────────────────────────────────────────────

class LLMResponse:
    """Returned by AnthropicModel.chat_async()."""
    def __init__(self, content: str):
        self.content = content


class TranscriptionResult:
    """Returned by speech_to_text_async. TuneAPI callers use `.to("text")`."""
    def __init__(self, text: str):
        self.text = text

    def to(self, key: str = "text"):
        return self.text if key == "text" else {"text": self.text}

    def __str__(self) -> str:
        return self.text


class ImageResponse:
    """Returned by image_gen_async. Callers read `.image` as a PIL Image."""
    def __init__(self, image, model: str = ""):
        self.image = image
        self.model = model


class EmbeddingResponse:
    """Returned by AnthropicModel.embedding_async() — mirrors the TuneAPI shape.

    Callers do `resp.embedding[0]` to get the vector, so `embedding` is a
    list-of-vectors even for a single input.
    """
    def __init__(self, embedding: List[List[float]]):
        self.embedding = embedding


def _to_openai_chunk(msg: Union[Message, dict, str]) -> str:
    """Format a message as an OpenAI-compatible SSE data: line."""
    if isinstance(msg, Message):
        content = msg.value
    elif isinstance(msg, dict):
        content = msg.get("content", "")
    else:
        content = str(msg)

    chunk = {
        "id":      f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object":  "chat.completion.chunk",
        "created": int(time.time()),
        "model":   _DEFAULT_MODEL,
        "choices": [{
            "index":         0,
            "delta":         {"role": "assistant", "content": content},
            "finish_reason": None,
        }],
    }
    return f"data: {json.dumps(chunk)}\n\n"


# chat.py calls ta.Openai(id="gpt-4o") because the old TuneAPI silently routed
# OpenAI model IDs to Anthropic.  Map them here so nothing breaks.
_OPENAI_TO_ANTHROPIC: dict[str, str] = {
    "gpt-4o":            _DEFAULT_MODEL,
    "gpt-4o-mini":       _DEFAULT_MODEL,
    "gpt-4":             _DEFAULT_MODEL,
    "gpt-4-turbo":       _DEFAULT_MODEL,
    "gpt-3.5-turbo":     _DEFAULT_MODEL,
    "gpt-4.1":           _DEFAULT_MODEL,
    "gpt-5.1-chat-latest": _DEFAULT_MODEL,
}


class AnthropicModel(ModelInterface):
    """
    Direct Anthropic SDK wrapper.  Replaces ta.Anthropic and ta.Openai.
    OpenAI model IDs (gpt-4o etc.) are silently remapped to the Anthropic default.
    """

    def __init__(
        self,
        id: str = _DEFAULT_MODEL,
        api_token: Optional[str] = None,
        **_kwargs,          # absorb unused params (base_url, extra_headers, …)
    ):
        import os

        self.model_id = _OPENAI_TO_ANTHROPIC.get(id, id)   # remap if needed

        # The chat key must be an Anthropic key. ASAM_OPENAI_TOKEN is the
        # historical name (it fed the TuneAPI proxy) and now holds sk-ant-…,
        # but allow an explicit ASAM_ANTHROPIC_TOKEN to take precedence.
        chat_key = os.getenv("ASAM_ANTHROPIC_TOKEN", "") or (api_token or "")
        self._client = anthropic.AsyncAnthropic(api_key=chat_key)

        # Embeddings, speech and images need a genuine OpenAI key. Anthropic
        # serves none of those, so this is kept separate from the chat key.
        self._embedding_token = os.getenv("ASAM_EMBEDDING_TOKEN", "")
        if not self._embedding_token and (api_token or "").startswith("sk-") \
                and not (api_token or "").startswith("sk-ant-"):
            # The configured token is actually an OpenAI key — reuse it.
            self._embedding_token = api_token

    def _openai(self):
        """AsyncOpenAI client for the endpoints Anthropic does not provide."""
        import os

        key = self._embedding_token or os.getenv("ASAM_EMBEDDING_TOKEN", "") \
            or os.getenv("ASAM_OPENAI_TOKEN", "")
        if not key or not key.startswith("sk-") or key.startswith("sk-ant-"):
            raise RuntimeError(
                "No OpenAI key configured. Speech, transcription and image "
                "generation require ASAM_OPENAI_TOKEN (or ASAM_EMBEDDING_TOKEN) "
                "to hold a real OpenAI key; Anthropic offers no equivalent API."
            )
        from openai import AsyncOpenAI
        return AsyncOpenAI(api_key=key)

    async def chat_async(
        self,
        thread: Thread,
        max_tokens: int = 1500,
    ) -> LLMResponse:
        system_prompt, messages = thread.to_anthropic()

        # Current models reject a conversation that ends with an assistant
        # turn (a "prefill"). Close it with a short user turn instead.
        if messages and messages[-1]["role"] == "assistant":
            logging.getLogger("app").warning(
                "llm_shim: thread ended with an assistant turn; adding a user turn"
            )
            messages.append({"role": "user", "content": "Please continue."})

        kwargs: dict = dict(
            model      = self.model_id,
            max_tokens = max_tokens,
            messages   = messages,
        )
        if system_prompt:
            kwargs["system"] = system_prompt
        if _uses_effort(self.model_id):
            kwargs["max_tokens"] = max_tokens + _THINKING_HEADROOM
            if _EFFORT in ("low", "medium", "high", "xhigh", "max"):
                kwargs["output_config"] = {"effort": _EFFORT}

        response = await self._client.messages.create(**kwargs)

        stop_reason = getattr(response, "stop_reason", None)
        if stop_reason == "refusal":
            logging.getLogger("app").warning(
                "llm_shim: model declined the request (%s)",
                getattr(getattr(response, "stop_details", None), "category", "unknown"),
            )
            return LLMResponse(content=_REFUSAL_REPLY)

        # Anthropic returns a list of content blocks; concatenate every text
        # block rather than assuming block 0 exists and is text. A response
        # with no text block would otherwise raise IndexError and surface to
        # the seeker as "Something unexpected interrupted the response".
        parts = [
            b.text for b in (response.content or [])
            if getattr(b, "type", None) == "text" and getattr(b, "text", None)
        ]
        if not parts and stop_reason == "max_tokens":
            logging.getLogger("app").warning(
                "llm_shim: reply ran out of tokens before any text "
                "(model=%s, max_tokens=%s)", self.model_id, kwargs["max_tokens"],
            )
        return LLMResponse(content="".join(parts))

    async def embedding_async(
        self,
        text: Union[str, List[str]],
        model: str = "text-embedding-3-small",
        **_kwargs,
    ) -> EmbeddingResponse:
        """
        Embeddings for vector search.  Anthropic does not serve an embeddings
        API, and the stored pgvector column was built with OpenAI's
        text-embedding-3-small, so we must call OpenAI directly to stay in the
        same vector space.

        Requires a real OpenAI key in ASAM_EMBEDDING_TOKEN (or an
        ASAM_OPENAI_TOKEN that is actually an OpenAI key).  If none is
        configured we raise, and the caller falls back to full-text search.
        """
        import os

        key = self._embedding_token or os.getenv("ASAM_EMBEDDING_TOKEN", "")
        if not key or not key.startswith("sk-") or key.startswith("sk-ant-"):
            raise RuntimeError(
                "No OpenAI embedding key configured (ASAM_EMBEDDING_TOKEN). "
                "Vector search unavailable; falling back to full-text search."
            )

        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=key)
        inputs = [text] if isinstance(text, str) else list(text)
        resp = await client.embeddings.create(model=model, input=inputs)
        return EmbeddingResponse(embedding=[d.embedding for d in resp.data])

    # ── Speech, transcription and images ────────────────────────────────────
    # Anthropic provides none of these, so they go to OpenAI. Signatures match
    # the old TuneAPI exactly so no call site needed changing.

    async def text_to_speech_async(
        self,
        prompt: str,
        voice: str = "onyx",
        model: str = "gpt-4o-mini-tts",
        instructions: Optional[str] = None,
        **_kwargs,
    ) -> bytes:
        """tt speech. Returns raw MP3 bytes, as the meditation pipeline expects."""
        client = self._openai()
        kwargs: dict = dict(model=model, voice=voice, input=prompt)
        if instructions:
            kwargs["instructions"] = instructions
        try:
            resp = await client.audio.speech.create(**kwargs)
        except Exception:
            # `instructions` is only supported by the gpt-4o-*-tts models. Retry
            # without it so an older model id still produces audio.
            kwargs.pop("instructions", None)
            resp = await client.audio.speech.create(**kwargs)
        content = getattr(resp, "content", None)
        return content if isinstance(content, (bytes, bytearray)) else await resp.aread()

    async def speech_to_text_async(
        self,
        prompt: str = "",
        audio: Optional[str] = None,
        model: str = "whisper-1",
        **_kwargs,
    ) -> "TranscriptionResult":
        """Transcribe an audio file path. Callers use `.to("text")`."""
        client = self._openai()
        with open(audio, "rb") as fh:
            resp = await client.audio.transcriptions.create(model=model, file=fh)
        return TranscriptionResult(getattr(resp, "text", "") or "")

    # gpt-image-1 accepts a different set of sizes and quality words than
    # dall-e-3, so call sites written for dall-e-3 need translating rather than
    # failing. Landscape maps to landscape, portrait to portrait.
    _GPT_IMAGE_SIZES = {
        "1792x1024": "1536x1024",
        "1024x1792": "1024x1536",
        "1536x1024": "1536x1024",
        "1024x1536": "1024x1536",
        "1024x1024": "1024x1024",
        "512x512":   "1024x1024",
        "256x256":   "1024x1024",
    }
    _GPT_IMAGE_QUALITY = {
        "standard": "medium", "hd": "high",
        "low": "low", "medium": "medium", "high": "high", "auto": "auto",
    }

    async def image_gen_async(
        self,
        prompt: str,
        n: int = 1,
        size: str = "1024x1024",
        quality: str = "standard",
        model: Optional[str] = None,
        **_kwargs,
    ) -> "ImageResponse":
        """Generate an image. Callers read `.image` as a PIL Image."""
        import base64
        import io
        import os

        client = self._openai()

        # Not every account has every image model. Try the configured one, then
        # fall back, so a model retirement does not silently break meditations.
        configured = model or os.getenv("ASAM_IMAGE_MODEL", "") or "gpt-image-1"
        candidates = [configured] + [
            m for m in ("gpt-image-1", "dall-e-3") if m != configured
        ]

        last_error: Optional[Exception] = None
        resp = None
        for candidate in candidates:
            if candidate.startswith("gpt-image"):
                kwargs = dict(
                    model=candidate, prompt=prompt, n=n,
                    size=self._GPT_IMAGE_SIZES.get(size, "1024x1024"),
                    quality=self._GPT_IMAGE_QUALITY.get(quality, "medium"),
                )
                attempts = [kwargs]           # always returns base64
            else:
                kwargs = dict(model=candidate, prompt=prompt, n=n,
                              size=size, quality=quality)
                attempts = [dict(kwargs, response_format="b64_json"), kwargs]

            for attempt in attempts:
                try:
                    resp = await client.images.generate(**attempt)
                    break
                except Exception as e:
                    last_error = e
                    if "response_format" not in str(e):
                        break
            if resp is not None:
                break

        if resp is None:
            raise last_error or RuntimeError("Image generation failed")

        from PIL import Image
        item = resp.data[0]
        used_model = candidate

        b64 = getattr(item, "b64_json", None)
        if b64:
            raw = base64.b64decode(b64)
            return ImageResponse(Image.open(io.BytesIO(raw)), used_model)

        url = getattr(item, "url", None)
        if not url:
            raise RuntimeError("Image API returned neither b64_json nor url")
        import httpx
        async with httpx.AsyncClient(timeout=60) as http:
            r = await http.get(url)
            r.raise_for_status()
            return ImageResponse(Image.open(io.BytesIO(r.content)), used_model)


class _TA:
    Anthropic       = AnthropicModel
    Openai          = AnthropicModel   # legacy alias — routes to Anthropic
    to_openai_chunk = staticmethod(_to_openai_chunk)


# ─────────────────────────────────────────────────────────────────────────────
# Public namespace singletons — imported just like tuneapi sub-modules
# ─────────────────────────────────────────────────────────────────────────────

tu = _TU()
tt = _TT()
ta = _TA()
