"""Anthropic (Claude) adapter: domain <-> Messages API."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import anthropic

from ...application.ports import LLMError, ModelCompleted, ModelEvent, ModelRequest, ModelResponse
from ...domain import (
    Message,
    OpaqueBlock,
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

PROVIDER = "anthropic"
FALLBACK_BETA = "server-side-fallback-2026-07-01"

_STOP_REASONS = {
    "end_turn": StopReason.END_TURN,
    "stop_sequence": StopReason.END_TURN,
    "tool_use": StopReason.TOOL_USE,
    "max_tokens": StopReason.MAX_TOKENS,
    "model_context_window_exceeded": StopReason.MAX_TOKENS,
    "refusal": StopReason.REFUSAL,
    "pause_turn": StopReason.PAUSE,
}

# Blocks that may be echoed from *before* a mid-output fallback boundary.
_KEEP_BEFORE_FALLBACK = {"text", "fallback"}


@dataclass(frozen=True)
class AnthropicSettings:
    model: str = "claude-opus-5-5"
    max_tokens: int = 64000
    effort: str = "high"  # claude-opus-5-5 defaults to "medium"; agents want more
    show_thinking: bool = False  # True -> display="summarized"
    fallbacks: bool = True  # server-side refusal fallback (fallbacks="default")
    json_retries: int = 2


class AnthropicLLM:
    name = PROVIDER

    def __init__(self, settings: AnthropicSettings, client: anthropic.AsyncAnthropic | None = None) -> None:
        self.settings = settings
        self.model = settings.model
        # Credentials: ANTHROPIC_API_KEY -> ANTHROPIC_AUTH_TOKEN -> `ant auth login` profile.
        # SDK retries are off: the agent loop owns retrying, so it is observable.
        self._client = client or anthropic.AsyncAnthropic(max_retries=0)

    # --------------------------------------------------------------- request

    def build_params(self, request: ModelRequest) -> dict[str, Any]:
        s = self.settings
        thinking: dict[str, Any] = {"type": "adaptive"}
        if s.show_thinking:
            thinking["display"] = "summarized"
        params: dict[str, Any] = {
            "model": s.model,
            "max_tokens": s.max_tokens,
            "system": request.system,
            "messages": to_anthropic_messages(request.messages),
            "tools": [to_anthropic_tool(t) for t in request.tools],
            "thinking": thinking,
            "output_config": {"effort": s.effort},
            # Auto-cache the growing conversation prefix.
            "cache_control": {"type": "ephemeral"},
        }
        if s.fallbacks and _supports_fallbacks(s.model):
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        params = self.build_params(request)
        attempts = 0
        while True:
            try:
                async with self._client.beta.messages.stream(**params) as stream:
                    async for event in stream:
                        if event.type == "text":
                            yield TextDelta(event.text)
                        elif event.type == "thinking" and event.thinking:
                            yield ReasoningDelta(event.thinking)
                    final = await stream.get_final_message()
                break
            except ValueError:
                # eager_input_streaming: the SDK could not parse a tool input at all.
                # No tool_use id to answer, so re-issue the turn (bounded).
                attempts += 1
                if attempts > self.settings.json_retries:
                    raise LLMError("model produced unparseable tool input", retryable=True) from None
            except anthropic.RateLimitError as e:
                raise LLMError(f"rate limited: {e.message}", retryable=True, retry_after=retry_after_seconds(e)) from e
            except anthropic.APIStatusError as e:
                raise LLMError(
                    f"Anthropic API {e.status_code}: {e.message}",
                    retryable=e.status_code >= 500,
                    retry_after=retry_after_seconds(e),
                    context_overflow=is_context_overflow(e.status_code, str(e.message)),
                ) from e
            except anthropic.APIConnectionError as e:
                raise LLMError(f"connection error: {e}", retryable=True) from e

        yield ModelCompleted(from_anthropic_message(final))


def _supports_fallbacks(model: str) -> bool:
    # Haiku has no server-side fallback; a fallbacks list there is a 400.
    return "haiku" not in model


# ----------------------------------------------------------------- mapping


def to_anthropic_tool(spec: ToolSpec) -> dict[str, Any]:
    return {
        "name": spec.name,
        "description": spec.description,
        "input_schema": dict(spec.input_schema),
        # Stream large inputs as generated; the agent loop validates before running.
        "eager_input_streaming": True,
    }


def to_anthropic_messages(messages: Sequence[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        content = _user_content(m) if m.role == "user" else _assistant_content(m)
        if content:
            out.append({"role": m.role, "content": content})
    return out


def _user_content(m: Message) -> list[dict[str, Any]]:
    results = [
        {"type": "tool_result", "tool_use_id": b.call_id, "content": b.content, "is_error": b.is_error}
        for b in m.blocks
        if isinstance(b, ToolResultBlock)
    ]
    texts = [{"type": "text", "text": b.text} for b in m.blocks if isinstance(b, TextBlock) and b.text]
    return results + texts  # tool_result blocks must come first


def _assistant_content(m: Message) -> list[dict[str, Any]]:
    own = m.origin == PROVIDER
    content: list[dict[str, Any]] = []
    for b in m.blocks:
        match b:
            case TextBlock(text=text):
                if text:
                    content.append({"type": "text", "text": text})
            case ToolCallBlock():
                content.append({"type": "tool_use", "id": b.id, "name": b.name, "input": dict(b.input or {})})
            case ReasoningBlock() | OpaqueBlock() if own and b.raw is not None:
                content.append(dict(b.raw))  # signed thinking / fallback: echo verbatim
            case _:
                pass  # other providers' reasoning is not readable here
    return content


def from_anthropic_message(msg: Any) -> ModelResponse:
    raw_blocks: list[dict[str, Any]] = [b.to_dict(mode="json") for b in msg.content]
    blocks = tuple(_to_domain_block(b) for b in _apply_fallback_echo_rule(raw_blocks))

    usage = msg.usage
    cache_read = getattr(usage, "cache_read_input_tokens", None) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", None) or 0
    # Anthropic's input_tokens excludes cached tokens; the domain counts the total.
    input_tokens = (usage.input_tokens or 0) + cache_read + cache_write
    detail = ""
    stop_details = getattr(msg, "stop_details", None)
    if msg.stop_reason == "refusal" and stop_details is not None:
        detail = f"category={getattr(stop_details, 'category', None)}"

    return ModelResponse(
        message=Message(role="assistant", blocks=blocks, origin=PROVIDER),
        stop_reason=_STOP_REASONS.get(msg.stop_reason or "", StopReason.OTHER),
        usage=Usage(input_tokens, usage.output_tokens or 0, cache_read, cache_write),
        detail=detail,
        model=getattr(msg, "model", None) or "",
    )


def _apply_fallback_echo_rule(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """After a mid-output fallback, blocks before the last `fallback` block other
    than text (and paired server-tool blocks) must not be echoed back. They never
    ran and never enter history, so drop them here."""
    last = max((i for i, b in enumerate(blocks) if b.get("type") == "fallback"), default=-1)
    if last <= 0:
        return blocks
    head = blocks[:last]
    result_ids = {b.get("tool_use_id") for b in head if str(b.get("type", "")).endswith("_tool_result")}
    kept = [
        b
        for b in head
        if b.get("type") in _KEEP_BEFORE_FALLBACK
        or str(b.get("type", "")).endswith("_tool_result")
        or (b.get("type") == "server_tool_use" and b.get("id") in result_ids)
    ]
    return kept + blocks[last:]


def _to_domain_block(b: Mapping[str, Any]):
    kind = b.get("type")
    if kind == "text":
        return TextBlock(text=b.get("text", ""))
    if kind == "tool_use":
        inp = b.get("input")
        if isinstance(inp, dict):
            return ToolCallBlock(id=b["id"], name=b["name"], input=inp)
        return ToolCallBlock(id=b["id"], name=b["name"], input=None, parse_error=f"non-object input: {inp!r}")
    if kind in ("thinking", "redacted_thinking"):
        return ReasoningBlock(text=b.get("thinking", "") or "", provider=PROVIDER, raw=dict(b))
    return OpaqueBlock(provider=PROVIDER, kind=str(kind), raw=dict(b))
