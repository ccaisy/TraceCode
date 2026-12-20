"""Provider-neutral message model.

Adapters translate between these types and each vendor's wire format.
`raw` / `origin` let adapters echo provider-specific payloads back verbatim
(e.g. signed thinking blocks) without the domain having to understand them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

Role = Literal["user", "assistant"]

RawPayload = Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class TextBlock:
    text: str
    raw: RawPayload = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class ToolCallBlock:
    id: str
    name: str
    input: Mapping[str, Any] | None
    parse_error: str | None = None
    raw: RawPayload = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class ToolResultBlock:
    call_id: str
    content: str
    is_error: bool = False
    raw: RawPayload = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class ReasoningBlock:
    """Model reasoning (Anthropic thinking, DeepSeek reasoning_content)."""

    text: str
    provider: str
    raw: RawPayload = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class OpaqueBlock:
    """Provider-private block the harness carries but never interprets."""

    provider: str
    kind: str
    raw: RawPayload = field(default=None, compare=False, repr=False)


Block = TextBlock | ToolCallBlock | ToolResultBlock | ReasoningBlock | OpaqueBlock


@dataclass(frozen=True, slots=True)
class Message:
    role: Role
    blocks: tuple[Block, ...]
    origin: str | None = None  # provider that produced this message, if any

    @staticmethod
    def user_text(text: str) -> Message:
        return Message(role="user", blocks=(TextBlock(text),))

    @property
    def text(self) -> str:
        return "".join(b.text for b in self.blocks if isinstance(b, TextBlock))

    @property
    def tool_calls(self) -> tuple[ToolCallBlock, ...]:
        return tuple(b for b in self.blocks if isinstance(b, ToolCallBlock))

    @property
    def tool_results(self) -> tuple[ToolResultBlock, ...]:
        return tuple(b for b in self.blocks if isinstance(b, ToolResultBlock))
