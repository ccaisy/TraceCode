"""Helpers shared by the LLM adapters."""

from __future__ import annotations

from typing import Any


def retry_after_seconds(error: Any) -> float | None:
    """Read a Retry-After header (seconds form) from an SDK error, if present."""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    for name in ("retry-after-ms", "retry-after"):
        value = headers.get(name)
        if value is None:
            continue
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            continue  # HTTP-date form: let the backoff decide
        return seconds / 1000 if name == "retry-after-ms" else seconds
    return None


# Phrases providers use when the prompt does not fit the model's context window
# (Anthropic: "prompt is too long: N tokens > M maximum"; OpenAI-compatible
# servers such as DeepSeek: "This model's maximum context length is N tokens").
_OVERFLOW_PHRASES = ("prompt is too long", "maximum context length", "context length exceeded",
                     "context_length_exceeded", "context window")


def is_context_overflow(status: int, message: str) -> bool:
    text = message.lower()
    return status in (400, 413) and any(p in text for p in _OVERFLOW_PHRASES)
