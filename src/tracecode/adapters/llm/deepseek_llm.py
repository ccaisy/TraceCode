"""DeepSeek adapter: domain <-> OpenAI-compatible Chat Completions.

Key rule (DeepSeek thinking mode): when a request carries `tools`, the
`reasoning_content` of *all* previous assistant turns must be passed back,
otherwise the API returns 400. Reasoning is therefore kept as a domain
ReasoningBlock and always serialized back.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import openai

from ...application.ports import LLMError, ModelCompleted, ModelEvent, ModelRequest, ModelResponse
from ...domain import (
    Message,
    ReasoningBlock,
    ReasoningDelta,
    StopReason,
    TextBlock,
    TextDelta,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
    Usage,
)
from ._errors import is_context_overflow, retry_after_seconds

PROVIDER = "deepseek"
DEFAULT_BASE_URL = "https://api.deepseek.com"

_FINISH_REASONS = {
    "stop": StopReason.END_TURN,
    "tool_calls": StopReason.TOOL_USE,
    "length": StopReason.MAX_TOKENS,
    "content_filter": StopReason.REFUSAL,
}


@dataclass(frozen=True)
class DeepSeekSettings:
    model: str = "deepseek-flash"
    base_url: str = DEFAULT_BASE_URL
    api_key: str | None = None  # falls back to DEEPSEEK_API_KEY
    thinking: bool = True
    effort: str = "high"  # low | high | max
    max_tokens: int | None = None


class DeepSeekLLM:
    name = PROVIDER

    def __init__(self, settings: DeepSeekSettings, client: openai.AsyncOpenAI | None = None) -> None:
        self.settings = settings
        self.model = settings.model
        if client is None:
            import os

            key = settings.api_key or os.environ.get("DEEPSEEK_API_KEY")
            if not key:
                raise LLMError("DEEPSEEK_API_KEY is not set")
            # SDK retries are off: the agent loop owns retrying, so it is observable.
            client = openai.AsyncOpenAI(api_key=key, base_url=settings.base_url, max_retries=0)
        self._client = client

    def build_params(self, request: ModelRequest) -> dict[str, Any]:
        s = self.settings
        params: dict[str, Any] = {
            "model": s.model,
            "messages": to_deepseek_messages(request.system, request.messages),
            "stream": True,
            "stream_options": {"include_usage": True},
            "extra_body": {"thinking": {"type": "enabled" if s.thinking else "disabled"}},
        }
        if request.tools:
            params["tools"] = [to_deepseek_tool(t) for t in request.tools]
        if s.thinking:
            params["reasoning_effort"] = s.effort
        if s.max_tokens:
            params["max_tokens"] = s.max_tokens
        return params

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        acc = _Accumulator()
        try:
            stream = await self._client.chat.completions.create(**self.build_params(request))
            async for chunk in stream:
                for event in acc.feed(chunk):
                    yield event
        except openai.RateLimitError as e:
            raise LLMError(f"rate limited: {e.message}", retryable=True, retry_after=retry_after_seconds(e)) from e
        except openai.APIStatusError as e:
            raise LLMError(
                f"DeepSeek API {e.status_code}: {e.message}",
                retryable=e.status_code >= 500,
                retry_after=retry_after_seconds(e),
                context_overflow=is_context_overflow(e.status_code, str(e.message)),
            ) from e
        except openai.APIConnectionError as e:
            raise LLMError(f"connection error: {e}", retryable=True) from e
        yield ModelCompleted(acc.result())


# ----------------------------------------------------------- stream state


@dataclass
class _ToolCallParts:
    id: str = ""
    name: str = ""
    arguments: str = ""


@dataclass
class _Accumulator:
    reasoning: list[str] = field(default_factory=list)
    content: list[str] = field(default_factory=list)
    tool_calls: dict[int, _ToolCallParts] = field(default_factory=dict)
    finish_reason: str | None = None
    usage: Usage = field(default_factory=Usage)
    model: str = ""

    def feed(self, chunk: Any) -> list[ModelEvent]:
        events: list[ModelEvent] = []
        if getattr(chunk, "usage", None):
            self.usage = _usage(chunk.usage)
        if not self.model and isinstance(getattr(chunk, "model", None), str):
            self.model = chunk.model
        if not chunk.choices:
            return events
        choice = chunk.choices[0]
        delta = choice.delta
        reasoning = getattr(delta, "reasoning_content", None)
        if reasoning:
            self.reasoning.append(reasoning)
            events.append(ReasoningDelta(reasoning))
        if delta.content:
            self.content.append(delta.content)
            events.append(TextDelta(delta.content))
        for tc in delta.tool_calls or []:
            parts = self.tool_calls.setdefault(tc.index, _ToolCallParts())
            if tc.id:
                parts.id = tc.id
            if tc.function is not None:
                if tc.function.name:
                    parts.name += tc.function.name
                if tc.function.arguments:
                    parts.arguments += tc.function.arguments
        if choice.finish_reason:
            self.finish_reason = choice.finish_reason
        return events

    def result(self) -> ModelResponse:
        blocks: list[Any] = []
        if self.reasoning:
            blocks.append(ReasoningBlock(text="".join(self.reasoning), provider=PROVIDER))
        text = "".join(self.content)
        if text:
            blocks.append(TextBlock(text))
        for index in sorted(self.tool_calls):
            blocks.append(_tool_call_block(self.tool_calls[index]))
        return ModelResponse(
            message=Message(role="assistant", blocks=tuple(blocks), origin=PROVIDER),
            stop_reason=_FINISH_REASONS.get(self.finish_reason or "", StopReason.OTHER),
            usage=self.usage,
            detail=self.finish_reason or "",
            model=self.model,
        )


def _usage(u: Any) -> Usage:
    # DeepSeek reports cache hits as `prompt_cache_hit_tokens`; OpenAI-style
    # servers use `prompt_tokens_details.cached_tokens`. Writes are not billed
    # separately, so cache_write stays 0.
    hit = getattr(u, "prompt_cache_hit_tokens", None)
    if hit is None:
        details = getattr(u, "prompt_tokens_details", None)
        hit = getattr(details, "cached_tokens", None)
    return Usage(u.prompt_tokens or 0, u.completion_tokens or 0, cache_read_tokens=hit or 0)


def _tool_call_block(parts: _ToolCallParts) -> ToolCallBlock:
    raw = {"arguments": parts.arguments}
    try:
        parsed = json.loads(parts.arguments or "{}")
    except json.JSONDecodeError as e:
        return ToolCallBlock(parts.id, parts.name, None, parse_error=f"{e}: {parts.arguments!r}", raw=raw)
    if not isinstance(parsed, dict):
        return ToolCallBlock(parts.id, parts.name, None, parse_error=f"non-object input: {parsed!r}", raw=raw)
    return ToolCallBlock(parts.id, parts.name, parsed, raw=raw)


# ----------------------------------------------------------------- mapping


def to_deepseek_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": spec.name, "description": spec.description, "parameters": dict(spec.input_schema)},
    }


def to_deepseek_messages(system: str, messages: Sequence[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}] if system else []
    for m in messages:
        if m.role == "user":
            # tool messages must directly follow the assistant message that called them
            for b in m.blocks:
                if isinstance(b, ToolResultBlock):
                    content = f"ERROR: {b.content}" if b.is_error else b.content
                    out.append({"role": "tool", "tool_call_id": b.call_id, "content": content})
            text = m.text
            if text:
                out.append({"role": "user", "content": text})
        else:
            out.append(_assistant_message(m))
    return out


def _assistant_message(m: Message) -> dict[str, Any]:
    reasoning = "".join(
        b.text for b in m.blocks if isinstance(b, ReasoningBlock) and b.provider == PROVIDER
    )
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": m.text,
        # Required on every prior assistant turn when the request carries tools.
        # Empty for turns produced by another provider.
        "reasoning_content": reasoning,
    }
    calls = m.tool_calls
    if calls:
        msg["tool_calls"] = [
            {
                "id": c.id,
                "type": "function",
                "function": {"name": c.name, "arguments": _arguments(c, own=m.origin == PROVIDER)},
            }
            for c in calls
        ]
    return msg


def _arguments(c: ToolCallBlock, *, own: bool) -> str:
    if own and c.raw is not None and "arguments" in c.raw:
        return str(c.raw["arguments"])  # echo exactly what the model produced
    return json.dumps(dict(c.input or {}), ensure_ascii=False)
