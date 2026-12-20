"""Stop reasons, turn outcomes and domain events.

The agent loop never prints; it publishes these events and inbound adapters
(CLI, web, logs) subscribe to render them.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .policy import Usage
from .tools import ToolCall, ToolOutput

# Durations in events are milliseconds measured with the loop's injected clock,
# so tests with a fake clock get exact values.


class StopReason(StrEnum):
    END_TURN = "end_turn"
    TOOL_USE = "tool_use"
    MAX_TOKENS = "max_tokens"
    REFUSAL = "refusal"
    PAUSE = "pause"
    OTHER = "other"


class TurnOutcome(StrEnum):
    DONE = "done"
    MAX_TOKENS = "max_tokens"
    REFUSAL = "refusal"
    BUDGET_EXHAUSTED = "budget_exhausted"
    CANCELLED = "cancelled"
    ERROR = "error"
    CONTEXT_OVERFLOW = "context_overflow"  # the prompt no longer fits and could not be compacted


@dataclass(frozen=True, slots=True)
class TurnStarted:
    """The turn begins; its user message goes at `message_index` (appended right
    after context providers ran, so it is already in the session by the first
    model call)."""

    session_id: str
    message_index: int


@dataclass(frozen=True, slots=True)
class ModelCallStarted:
    """Attempt `attempt` (0 = first try) of model call number `step` (1-based)."""

    step: int
    attempt: int
    provider: str
    model: str


@dataclass(frozen=True, slots=True)
class ModelCallFinished:
    step: int
    attempt: int
    provider: str
    model: str  # the model that actually served the call, if the provider said
    stop_reason: StopReason
    usage: Usage
    latency_ms: float
    ttft_ms: float | None  # time to the first streamed delta; None if nothing streamed


@dataclass(frozen=True, slots=True)
class ModelCallFailed:
    """The attempt raised. `will_retry` is True when ModelRetrying follows."""

    step: int
    attempt: int
    provider: str
    model: str
    error: str
    will_retry: bool
    latency_ms: float
    ttft_ms: float | None


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ReasoningDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ToolCallStarted:
    call: ToolCall


@dataclass(frozen=True, slots=True)
class ToolCallFinished:
    """`output` is what the model gets, after hooks (e.g. a large output replaced by a
    preview and a file path); `raw_chars` is the size the tool itself produced."""

    call: ToolCall
    output: ToolOutput
    latency_ms: float = 0.0
    raw_chars: int | None = None  # None = same as len(output.content)


@dataclass(frozen=True, slots=True)
class ToolCallDenied:
    call: ToolCall
    reason: str
    by: str = "user"  # "user" (declined at the prompt) | "rule" | "policy"


@dataclass(frozen=True, slots=True)
class ToolCallInvalid:
    """The call never ran: unknown tool, unparseable or schema-invalid input."""

    call_id: str
    name: str
    error: str


@dataclass(frozen=True, slots=True)
class ApprovalRequested:
    call: ToolCall


@dataclass(frozen=True, slots=True)
class ApprovalResolved:
    call: ToolCall
    allowed: bool
    always: bool
    latency_ms: float  # time spent waiting for the user


@dataclass(frozen=True, slots=True)
class ModelRetrying:
    """A retryable model error; the call is re-issued after `delay_s`.

    `partial_output` is True when deltas of the failed attempt were already
    published, so a renderer knows that text is being discarded.
    """

    attempt: int
    max_retries: int
    delay_s: float
    error: str
    partial_output: bool


@dataclass(frozen=True, slots=True)
class ContextInjected:
    """A context provider (e.g. memory recall) ran before the user message was
    appended. Its text, if any, went into that user message, never into the
    system prompt. `error` is set when the provider failed and nothing was added."""

    source: str
    item_ids: tuple[str, ...]
    chars: int
    latency_ms: float
    error: str = ""


@dataclass(frozen=True, slots=True)
class CompactionStarted:
    """The loop is about to summarize the conversation (phase 4)."""

    session_id: str
    reason: str  # auto | overflow | manual
    tokens_before: int  # estimated size of the next request


@dataclass(frozen=True, slots=True)
class ContextCompacted:
    """A compaction attempt ended. On success a Checkpoint was appended at `upto`
    and the next request starts with the summary, so it misses the prompt cache once.
    On failure `error` is set and the session is unchanged."""

    session_id: str
    reason: str
    tokens_before: int
    tokens_after: int  # estimated size of the request after compaction
    upto: int  # checkpoint index (messages before it are summarized)
    summarized: int  # messages newly folded into the summary
    kept: int  # messages kept verbatim after the checkpoint
    summary_chars: int
    mode: str  # "prefix" (same prefix + instruction, cache-friendly) | "transcript" (rendered, trimmed)
    model: str
    usage: Usage
    latency_ms: float
    error: str = ""


@dataclass(frozen=True, slots=True)
class ReminderInjected:
    """A `<system-reminder>` was added to a user message before it was appended (phase 4)."""

    source: str  # e.g. "budget", "plan"
    chars: int
    step: int  # model calls already made in this turn


@dataclass(frozen=True, slots=True)
class Notice:
    message: str


@dataclass(frozen=True, slots=True)
class SubagentEvent:
    """An event of a sub-agent's turn, forwarded to its parent's sink (phase 6).

    `call_id` is the parent's spawn_agent call; a grandchild's events arrive wrapped
    twice. Renderers and the tracer unwrap them; nothing is printed by the loop."""

    call_id: str
    agent_id: str  # e.g. "explorer-1"; unique within the main agent's tree
    role: str
    depth: int  # 1 = spawned by the main agent
    event: DomainEvent

    def innermost(self) -> tuple[tuple[str, ...], DomainEvent]:
        """(agent ids from outermost to innermost, the original event)."""
        path: list[str] = []
        event: DomainEvent = self
        while isinstance(event, SubagentEvent):
            path.append(event.agent_id)
            event = event.event
        return tuple(path), event


@dataclass(frozen=True, slots=True)
class TurnFinished:
    outcome: TurnOutcome
    steps: int
    usage: Usage
    detail: str = ""
    latency_ms: float = 0.0


DomainEvent = (
    TurnStarted
    | ModelCallStarted
    | ModelCallFinished
    | ModelCallFailed
    | TextDelta
    | ReasoningDelta
    | ToolCallStarted
    | ToolCallFinished
    | ToolCallDenied
    | ToolCallInvalid
    | ApprovalRequested
    | ApprovalResolved
    | ModelRetrying
    | ContextInjected
    | CompactionStarted
    | ContextCompacted
    | ReminderInjected
    | Notice
    | SubagentEvent
    | TurnFinished
)
