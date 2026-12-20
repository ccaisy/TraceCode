"""Ports: interfaces the application needs; adapters implement them."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from ..domain import (
    DomainEvent,
    MemoryItem,
    MemoryKind,
    Message,
    Notice,
    Principal,
    ReasoningDelta,
    Session,
    StopReason,
    TextDelta,
    ToolCall,
    ToolOutput,
    ToolSpec,
    Usage,
)

# ---------------------------------------------------------------- LLM port


@dataclass(frozen=True, slots=True)
class ModelRequest:
    system: str
    messages: Sequence[Message]
    tools: Sequence[ToolSpec]


@dataclass(frozen=True, slots=True)
class ModelResponse:
    message: Message  # role="assistant", origin=<provider name>
    stop_reason: StopReason
    usage: Usage
    detail: str = ""  # e.g. refusal category / raw provider stop reason
    model: str = ""  # model that served the call as reported by the provider ("" = unknown)


@dataclass(frozen=True, slots=True)
class ModelCompleted:
    response: ModelResponse


ModelEvent = TextDelta | ReasoningDelta | ModelCompleted


class LLMError(RuntimeError):
    """Provider error. The agent loop retries it when `retryable` is set,
    waiting at least `retry_after` seconds if the provider sent one.
    `context_overflow` marks "the prompt is too long": the loop compacts the
    conversation and tries again instead of failing the turn."""

    def __init__(
        self, message: str, *, retryable: bool = False, retry_after: float | None = None,
        context_overflow: bool = False,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after
        self.context_overflow = context_overflow


@runtime_checkable
class LLMPort(Protocol):
    name: str  # provider name, matches Message.origin
    model: str

    def stream(self, request: ModelRequest) -> AsyncIterator[ModelEvent]:
        """Yield deltas; the final event MUST be ModelCompleted."""
        ...


# --------------------------------------------------------------- tool port


@dataclass(frozen=True, slots=True)
class ToolContext:
    call_id: str
    session_id: str
    # The calling turn's usage before this step's tools ran, and how many calls of the
    # same tool run in this step (a sub-agent's token budget is a share of what is left).
    turn_usage: Usage = field(default_factory=Usage)
    parallel: int = 1


@runtime_checkable
class ToolPort(Protocol):
    spec: ToolSpec

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput: ...


# ----------------------------------------------------------- approval port


class ApprovalAnswer(StrEnum):
    ALLOW_ONCE = "allow_once"
    ALLOW_ALWAYS = "allow_always"
    DENY = "deny"


class ApprovalPort(Protocol):
    async def ask(self, call: ToolCall, spec: ToolSpec) -> ApprovalAnswer: ...


# -------------------------------------------------------------- event port


class EventSinkPort(Protocol):
    def publish(self, event: DomainEvent) -> None: ...


class NullSink:
    def publish(self, event: DomainEvent) -> None:
        pass


class FanoutSink:
    """Publish every event to several sinks (e.g. console + tracer).

    A sink that raises never breaks the turn or starves the other sinks: the
    error is swallowed and the remaining sinks get one Notice about it.
    """

    def __init__(self, *sinks: EventSinkPort) -> None:
        self.sinks = sinks
        self._reported: set[int] = set()

    def publish(self, event: DomainEvent) -> None:
        for i, sink in enumerate(self.sinks):
            try:
                sink.publish(event)
            except Exception as exc:  # observability must not kill the agent
                if i in self._reported:
                    continue
                self._reported.add(i)
                notice = Notice(f"{type(sink).__name__} failed (reported once): {type(exc).__name__}: {exc}")
                for j, other in enumerate(self.sinks):
                    if j != i:
                        with contextlib.suppress(Exception):
                            other.publish(notice)


# ---------------------------------------------------------- context port


@dataclass(frozen=True, slots=True)
class InjectedContext:
    source: str  # e.g. "memory"; shows up in events and traces
    text: str  # appended to the turn's user message as its own text block
    item_ids: tuple[str, ...] = ()


class ContextProviderPort(Protocol):
    """Adds per-turn context (recalled memories, later plan reminders) to the
    turn's user message. The result is stored in the session like any other
    message content, so later requests keep a byte-identical prefix."""

    async def provide(self, session: Session, user_text: str) -> InjectedContext | None: ...


# ------------------------------------------------------ tool output store


class OutputStorePort(Protocol):
    """Keeps large tool outputs out of the context (phase 4). The returned path
    must be readable with the agent's own file tools (workspace-relative)."""

    def save(self, call_id: str, content: str) -> str: ...


# -------------------------------------------------------------- clock port


class ClockPort(Protocol):
    def monotonic(self) -> float:
        """Seconds on a monotonic clock; only differences are meaningful."""
        ...

    def wall(self) -> float:
        """Seconds since the Unix epoch, for timestamps."""
        ...


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def wall(self) -> float:
        return time.time()


# ----------------------------------------------------- session repository


@dataclass(frozen=True, slots=True)
class SessionSummary:
    id: str
    created_at: str  # ISO 8601
    updated_at: str  # ISO 8601
    message_count: int
    title: str  # first user prompt, shortened


class SessionNotFoundError(LookupError):
    pass


class SessionRepositoryPort(Protocol):
    """Durable, append-only storage for sessions."""

    def sync(self, session: Session) -> None:
        """Persist every message of `session` not stored yet. Idempotent."""
        ...

    def load(self, session_id: str) -> Session:
        """Load by id or unique id prefix; raises SessionNotFoundError."""
        ...

    def list_sessions(self, limit: int = 20) -> list[SessionSummary]:
        """Most recently updated first."""
        ...


class OwnedSessionRepositoryPort(SessionRepositoryPort, Protocol):
    """One owner's sessions (phase 5). Ids are exact here: no prefix matching."""

    def create(self, session: Session) -> None:
        """Make an empty session visible (load / list) before its first turn."""
        ...

    def read_messages(self, session_id: str) -> tuple[str, list[Message]]:
        """Full id and stored messages, read-only (safe while a turn appends)."""
        ...


class SessionStorePort(Protocol):
    """Sessions of many owners. The only way in is `for_owner`, so a repository
    that is not scoped to a principal cannot be obtained; another owner's
    session id behaves exactly like a missing one."""

    def for_owner(self, owner: Principal) -> OwnedSessionRepositoryPort: ...


# ---------------------------------------------- coordination ports (phase 5)


class SessionBusyError(RuntimeError):
    """Another turn of the same session is running."""


class SessionLockLostError(RuntimeError):
    """The session lock expired or was taken over while the turn ran; the turn was cancelled."""


class RateLimitedError(RuntimeError):
    def __init__(self, retry_after_s: float) -> None:
        super().__init__(f"rate limited; retry after {retry_after_s:.1f}s")
        self.retry_after_s = retry_after_s


class LeasePort(Protocol):
    """A held lock. `lost` is set when the holder can no longer prove ownership
    (renewal failed, or the key now holds someone else's token)."""

    @property
    def lost(self) -> asyncio.Event: ...

    async def release(self) -> None:
        """Release if still held by this lease (never deletes another holder's lock). Idempotent."""
        ...


class SessionLockPort(Protocol):
    async def acquire(self, key: str) -> LeasePort | None:
        """Take the lock without waiting; None if someone else holds it."""
        ...


@dataclass(frozen=True, slots=True)
class RateDecision:
    allowed: bool
    retry_after_s: float = 0.0  # when not allowed: wait at least this long


class RateLimiterPort(Protocol):
    async def take(self, key: str, cost: float = 1.0) -> RateDecision:
        """Atomically take `cost` tokens from the bucket of `key` if it has them."""
        ...


# ------------------------------------------------------------ memory ports


@dataclass(frozen=True, slots=True)
class MemoryQuery:
    user_id: str
    workspace_id: str | None  # current workspace; workspace-scoped memories of other workspaces never match
    text: str
    now: float  # wall clock, for TTL
    vector: Sequence[float] | None = None  # query embedding; None skips the vector channel
    top_n: int = 20  # per channel
    as_of: float | None = None  # valid-time point (includes superseded history); None = live memories only
    kinds: frozenset[MemoryKind] | None = None  # None = every kind
    cjk_terms: bool = True  # Chinese bigrams in the keyword channel (off when a vector channel runs)


@dataclass(frozen=True, slots=True)
class MemoryHits:
    """Per-channel rankings, unfused. Fusion (`rrf_fuse`) and reranking happen in
    the application, so swapping the store never changes how results are combined."""

    ranked: Mapping[str, Sequence[str]]  # channel ("bm25", "vector") -> ids, best first
    items: Mapping[str, MemoryItem]  # every id that appears in `ranked`
    # channel -> id -> raw score, higher is better (bm25: share of query terms matched,
    # vector: cosine similarity). Only linear fusion (an ablation) reads it.
    scores: Mapping[str, Mapping[str, float]] = field(default_factory=dict)


class MemoryNotFoundError(LookupError):
    pass


class MemoryStorePort(Protocol):
    """Versioned memory storage. Every call names the owner, so a forgotten
    filter cannot leak another user's memories; an id owned by someone else
    behaves exactly like a missing one."""

    async def upsert(self, item: MemoryItem, vector: Sequence[float] | None = None) -> None:
        """Insert or replace by id."""
        ...

    async def supersede(
        self, user_id: str, old_id: str, new: MemoryItem, now: float, vector: Sequence[float] | None = None
    ) -> MemoryItem:
        """Atomically store `new` and mark `old_id` superseded by it; returns the closed old item.
        Raises MemoryNotFoundError, or MemoryInvariantError if the transition is invalid."""
        ...

    async def merge(
        self, user_id: str, old_ids: Sequence[str], new: MemoryItem, now: float,
        vector: Sequence[float] | None = None,
    ) -> list[MemoryItem]:
        """Atomically store `new` and mark every `old_ids` memory superseded by it
        (consolidation); returns the closed olds. Same errors as `supersede`."""
        ...

    async def retract(self, user_id: str, memory_id: str, now: float) -> MemoryItem:
        """Soft delete (model-initiated). Raises MemoryNotFoundError / MemoryInvariantError."""
        ...

    async def restore(self, user_id: str, memory_id: str, now: float) -> MemoryItem:
        """Undo `retract`."""
        ...

    async def purge(self, user_id: str, memory_id: str) -> int:
        """Physically delete the memory and its whole lineage (user-initiated). Returns rows removed."""
        ...

    async def purge_all(self, user_id: str, workspace_id: str | None = None) -> int:
        """Physically delete every memory of the user, or only those scoped to `workspace_id`."""
        ...

    async def get(self, user_id: str, memory_id: str) -> MemoryItem | None: ...

    async def history(self, user_id: str, memory_id: str) -> list[MemoryItem]:
        """The memory's lineage, oldest first; empty if not found."""
        ...

    async def list_by_scope(
        self, user_id: str, workspace_id: str | None, include_inactive: bool = False
    ) -> list[MemoryItem]:
        """Memories visible in `workspace_id`, newest first."""
        ...

    async def search(self, query: MemoryQuery) -> MemoryHits: ...

    async def mark_used(self, user_id: str, memory_ids: Sequence[str], now: float) -> None:
        """Set last_used_at and increment use_count (feed decay and frequency weighting)."""
        ...


class EmbeddingPort(Protocol):
    name: str  # model identifier; vectors from different models are not comparable
    dim: int

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One vector per text, in order."""
        ...
