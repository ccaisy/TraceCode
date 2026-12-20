"""Tracing: turn domain events into spans.

One trace per turn. Span tree:

    turn
    ├── model_call   (one per attempt; retried attempts end with status "error")
    ├── context      (one per context provider, e.g. memory recall, before step 1)
    ├── compaction   (phase 4: summarizing older messages into a checkpoint)
    ├── approval     (time spent waiting for the user)
    └── tool_call    (executed, denied or invalid calls)
        └── subagent (phase 6: a spawn_agent call's sub-agent turn, with the same
                      children as a turn, nested as deep as sub-agents go)

Root events: retry, notice, reminder (phase 4). The first model_call after a
compaction carries `after_compaction=True`: its prompt prefix changed, so it
pays for a cache miss.

Sub-agent events reach the parent's sink wrapped in `SubagentEvent`; the tracer
feeds each sub-agent's events to a nested tracer and, when that turn ends, merges
its spans into the parent's trace (same trace id, root parented to the spawn_agent
tool_call span). So one trace holds the whole tree and is exported once.
`Trace.children()` returns only the agent's own spans; `descendants()` everything.

`Tracer` is just another EventSinkPort, so the agent loop does not know it
exists. When a turn finishes, the finished `Trace` is handed to every
`TraceExporterPort` (JSONL file, OpenTelemetry, ...).

Work outside a turn (e.g. the background memory update after it) records its
own trace through `Tracer.standalone(...)`, a `TraceBuilder` with its own state,
so it can run concurrently with the next turn without mixing spans.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..domain import (
    ApprovalRequested,
    ApprovalResolved,
    ContextCompacted,
    ContextInjected,
    DomainEvent,
    ModelCallFailed,
    ModelCallFinished,
    ModelCallStarted,
    ModelRetrying,
    Notice,
    ReminderInjected,
    SubagentEvent,
    ToolCallDenied,
    ToolCallFinished,
    ToolCallInvalid,
    ToolCallStarted,
    TurnFinished,
    TurnOutcome,
    TurnStarted,
    Usage,
)
from .ports import ClockPort, SystemClock

TURN, MODEL_CALL, TOOL_CALL, APPROVAL, CONTEXT = "turn", "model_call", "tool_call", "approval", "context"
COMPACTION = "compaction"  # child of a turn, or the root of a manual /compact trace (phase 4)
MEMORY_UPDATE = "memory_update"  # root of a background memory update trace (phase 3b)
CONSOLIDATION = "memory_consolidation"  # root of a memory consolidation trace (phase 3b)
SUBAGENT = "subagent"  # root of a sub-agent's turn, nested under a spawn_agent tool_call (phase 6)
_ERROR_CHARS = 300


@dataclass(frozen=True, slots=True)
class SpanEvent:
    name: str
    time: float  # Unix epoch seconds
    attributes: Mapping[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Span:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    start_time: float  # Unix epoch seconds
    duration_ms: float = 0.0
    status: str = "ok"  # "ok" | "error"
    attributes: dict[str, Any] = field(default_factory=dict)
    events: list[SpanEvent] = field(default_factory=list)

    @property
    def end_time(self) -> float:
        return self.start_time + self.duration_ms / 1000.0


@dataclass(frozen=True, slots=True)
class Trace:
    trace_id: str
    session_id: str
    spans: tuple[Span, ...]  # root first, the rest by start time

    @property
    def root(self) -> Span:
        return self.spans[0]

    def _nested(self) -> set[str]:
        """Ids of spans that belong to sub-agents (a `subagent` span and everything under it)."""
        parents = {s.span_id: s.parent_span_id for s in self.spans}
        names = {s.span_id: s.name for s in self.spans}
        root_id = self.root.span_id
        nested: set[str] = set()
        for span in self.spans[1:]:
            current: str | None = span.span_id
            while current is not None and current != root_id:
                if names.get(current) == SUBAGENT:
                    nested.add(span.span_id)
                    break
                current = parents.get(current)
        return nested

    def children(self, name: str | None = None) -> list[Span]:
        """This agent's own spans (sub-agents' spans excluded)."""
        nested = self._nested() if any(s.name == SUBAGENT for s in self.spans[1:]) else set()
        return [s for s in self.spans[1:] if s.span_id not in nested and (name is None or s.name == name)]

    def descendants(self, name: str | None = None) -> list[Span]:
        """Every span but the root, sub-agents' included."""
        return [s for s in self.spans[1:] if name is None or s.name == name]

    def subagents(self) -> list[Span]:
        """The `subagent` spans started by this agent itself (not by its sub-agents)."""
        own = {s.span_id for s in self.children()} | {self.root.span_id}
        order = {s.span_id: i for i, s in enumerate(self.spans)}
        found = [s for s in self.spans[1:] if s.name == SUBAGENT and s.parent_span_id in own]
        # by start, ties in the order of the spawning calls (a merged sub-agent lands where it finished)
        return sorted(found, key=lambda s: (s.start_time, order.get(s.parent_span_id or "", 0)))

    def subtree(self, span: Span) -> Trace:
        """The part of this trace under `span` (inclusive), as a trace rooted at it."""
        inside = {span.span_id}
        grew = True
        while grew:  # usually one pass: parents start before their children
            grew = False
            for s in self.spans:
                if s.span_id not in inside and s.parent_span_id in inside:
                    inside.add(s.span_id)
                    grew = True
        below = [s for s in self.spans if s.span_id in inside and s is not span]
        return Trace(self.trace_id, str(span.attributes.get("session_id", self.session_id)), (span, *below))


class TraceExporterPort(Protocol):
    def export(self, trace: Trace) -> None: ...


class TraceStorePort(TraceExporterPort, Protocol):
    def load(self, session_id: str) -> list[Trace]:
        """Every stored trace of the session, oldest first."""
        ...


def usage_attributes(usage: Usage) -> dict[str, int]:
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
    }


def usage_from(attributes: Mapping[str, Any]) -> Usage:
    return Usage(
        int(attributes.get("input_tokens", 0)),
        int(attributes.get("output_tokens", 0)),
        int(attributes.get("cache_read_tokens", 0)),
        int(attributes.get("cache_write_tokens", 0)),
    )


def compaction_attributes(e: ContextCompacted) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "reason": e.reason, "tokens_before": e.tokens_before, "tokens_after": e.tokens_after, "upto": e.upto,
        "summarized": e.summarized, "kept": e.kept, "summary_chars": e.summary_chars, "mode": e.mode,
        "model": e.model, "cache_invalidated": not e.error, **usage_attributes(e.usage),
    }
    if e.error:
        attrs["error"] = _short(e.error)
    return attrs


def _short(text: str) -> str:
    text = text.strip()
    return text if len(text) <= _ERROR_CHARS else text[: _ERROR_CHARS - 3] + "..."


def _new_span_id() -> str:
    return uuid.uuid4().hex[:16]


def _new_trace_id() -> str:
    return uuid.uuid4().hex


class Tracer:
    """EventSinkPort that builds one Trace per turn and exports it when the turn ends.

    `parent_span_id` makes every root span a child of an outer span - reserved
    for sub-agents, whose turns nest under the parent agent's tool call.
    """

    def __init__(
        self,
        exporters: Sequence[TraceExporterPort] = (),
        *,
        clock: ClockPort | None = None,
        new_span_id: Callable[[], str] = _new_span_id,
        new_trace_id: Callable[[], str] = _new_trace_id,
        parent_span_id: str | None = None,
        attributes: Mapping[str, Any] | None = None,
        root_name: str = TURN,
    ) -> None:
        self.exporters = list(exporters)
        self.clock = clock or SystemClock()
        self._new_span_id = new_span_id
        self._new_trace_id = new_trace_id
        self.parent_span_id = parent_span_id
        self.attributes = dict(attributes or {})
        self.root_name = root_name
        self.last_trace: Trace | None = None
        self._reset()

    def _reset(self) -> None:
        self._root: Span | None = None
        self._session_id = ""
        self._spans: list[Span] = []
        self._open: dict[tuple[str, Any], tuple[Span, float]] = {}  # key -> (span, monotonic start)
        self._step = 0
        self._wall0 = self._mono0 = 0.0
        self._after_compaction = False
        self._subagents: dict[str, Tracer] = {}  # agent id -> tracer of its running turn

    # --------------------------------------------------------------- events

    def publish(self, event: DomainEvent) -> None:
        if isinstance(event, TurnStarted):
            self._start_turn(event)
            return
        if self._root is None:
            if isinstance(event, ContextCompacted):  # manual /compact between turns
                self._standalone_compaction(event)
            return  # other events outside a turn are not traced
        match event:
            case ModelCallStarted(step=step, attempt=attempt, provider=provider, model=model):
                self._step = step
                attrs = {"step": step, "attempt": attempt, "provider": provider, "model": model}
                if self._after_compaction:
                    attrs["after_compaction"] = True
                    self._after_compaction = False
                self._open_span((MODEL_CALL, (step, attempt)), MODEL_CALL, attrs)
            case ModelCallFinished() as e:
                attrs: dict[str, Any] = {
                    "model": e.model, "stop_reason": e.stop_reason.value, **usage_attributes(e.usage),
                }
                if e.ttft_ms is not None:
                    attrs["ttft_ms"] = e.ttft_ms
                self._close_span((MODEL_CALL, (e.step, e.attempt)), attrs, latency_ms=e.latency_ms)
            case ModelCallFailed() as e:
                attrs = {"error": _short(e.error), "will_retry": e.will_retry}
                if e.ttft_ms is not None:
                    attrs["ttft_ms"] = e.ttft_ms
                self._close_span((MODEL_CALL, (e.step, e.attempt)), attrs, latency_ms=e.latency_ms, status="error")
            case ModelRetrying() as e:
                self._root.events.append(SpanEvent("retry", self._now(), {
                    "attempt": e.attempt, "delay_s": e.delay_s, "error": _short(e.error),
                    "partial_output": e.partial_output,
                }))
            case ApprovalRequested(call=call):
                self._open_span((APPROVAL, call.id), APPROVAL, {"tool": call.name, "call_id": call.id})
            case ApprovalResolved() as e:
                self._close_span((APPROVAL, e.call.id), {"allowed": e.allowed, "always": e.always},
                                 latency_ms=e.latency_ms)
            case ToolCallStarted(call=call):
                self._open_span((TOOL_CALL, call.id), TOOL_CALL,
                                {"tool": call.name, "call_id": call.id, "step": self._step})
            case ToolCallFinished(call=call, output=out, latency_ms=latency, raw_chars=raw):
                attrs = {"outcome": "error" if out.is_error else "ok", "output_chars": len(out.content)}
                if raw is not None:
                    attrs["raw_chars"] = raw  # a hook replaced the output (e.g. offloaded to a file)
                if out.is_error:
                    attrs["error"] = _short(out.content)
                self._close_span((TOOL_CALL, call.id), attrs, latency_ms=latency,
                                 status="error" if out.is_error else "ok")
            case ToolCallDenied(call=call, reason=reason, by=by):
                self._instant_span(TOOL_CALL, {
                    "tool": call.name, "call_id": call.id, "step": self._step,
                    "outcome": "denied", "denied_by": by, "error": reason,
                })
            case ToolCallInvalid(call_id=call_id, name=name, error=error):
                self._instant_span(TOOL_CALL, {
                    "tool": name, "call_id": call_id, "step": self._step,
                    "outcome": "invalid", "error": _short(error),
                }, status="error")
            case ContextInjected() as e:
                attrs: dict[str, Any] = {"source": e.source, "items": len(e.item_ids), "chars": e.chars}
                if e.item_ids:
                    attrs["item_ids"] = list(e.item_ids)
                if e.error:
                    attrs["error"] = _short(e.error)
                span = self._child(CONTEXT, attrs, status="error" if e.error else "ok")
                span.start_time -= e.latency_ms / 1000.0
                span.duration_ms = e.latency_ms
            case ContextCompacted() as e:
                span = self._child(COMPACTION, compaction_attributes(e), status="error" if e.error else "ok")
                span.start_time -= e.latency_ms / 1000.0
                span.duration_ms = e.latency_ms
                if not e.error:
                    self._after_compaction = True
            case ReminderInjected(source=source, chars=chars, step=step):
                self._root.events.append(SpanEvent("reminder", self._now(),
                                                   {"source": source, "chars": chars, "step": step}))
            case Notice(message=message):
                self._root.events.append(SpanEvent("notice", self._now(), {"message": _short(message)}))
            case SubagentEvent() as e:
                self._subagent(e)
            case TurnFinished() as e:
                self._finish_turn(e)

    def _subagent(self, e: SubagentEvent) -> None:
        """Route a sub-agent's event to its own tracer; merge its spans in when its turn ends."""
        assert self._root is not None
        sub = self._subagents.get(e.agent_id)
        if sub is None:
            if not isinstance(e.event, TurnStarted):
                return
            entry = self._open.get((TOOL_CALL, e.call_id))
            root = self._root
            sub = Tracer(
                (), clock=self.clock, new_span_id=self._new_span_id, new_trace_id=lambda: root.trace_id,
                parent_span_id=entry[0].span_id if entry else root.span_id,
                attributes={"agent_id": e.agent_id, "role": e.role, "depth": e.depth, "call_id": e.call_id},
                root_name=SUBAGENT,
            )
            self._subagents[e.agent_id] = sub
        sub.publish(e.event)
        if isinstance(e.event, TurnFinished):
            del self._subagents[e.agent_id]
            if sub.last_trace is not None:
                self._spans.extend(sub.last_trace.spans)

    def standalone(self, name: str, session_id: str, **attributes: Any) -> TraceBuilder:
        """Start a trace that is not a turn; export it with `TraceBuilder.finish`."""
        return TraceBuilder(self, name, session_id, attributes)

    def _standalone_compaction(self, event: ContextCompacted) -> None:
        builder = self.standalone(COMPACTION, event.session_id, **compaction_attributes(event))
        builder.root.start_time -= event.latency_ms / 1000.0
        builder.root.duration_ms = event.latency_ms
        builder.root.status = "error" if event.error else "ok"
        builder.trace = Trace(builder.root.trace_id, event.session_id, (builder.root,))
        self.last_trace = builder.trace
        self._export(builder.trace)

    # -------------------------------------------------------------- helpers

    def _now(self) -> float:
        """Wall time derived from the monotonic clock since the turn started.

        Reading the wall clock for every span would let a clock step (NTP or
        WSL2 time sync) open phantom gaps or overlaps inside one trace."""
        return self._wall0 + (self.clock.monotonic() - self._mono0)

    def _start_turn(self, event: TurnStarted) -> None:
        self._reset()
        self._session_id = event.session_id
        self._wall0, self._mono0 = self.clock.wall(), self.clock.monotonic()
        self._root = Span(
            trace_id=self._new_trace_id(),
            span_id=self._new_span_id(),
            parent_span_id=self.parent_span_id,
            name=self.root_name,
            start_time=self._wall0,
            attributes={**self.attributes, "session_id": event.session_id, "message_index": event.message_index},
        )
        self._open[(TURN, None)] = (self._root, self._mono0)

    def _child(self, name: str, attributes: dict[str, Any], status: str = "ok") -> Span:
        assert self._root is not None
        span = Span(self._root.trace_id, self._new_span_id(), self._root.span_id, name,
                    self._now(), status=status, attributes=attributes)
        self._spans.append(span)
        return span

    def _open_span(self, key: tuple[str, Any], name: str, attributes: dict[str, Any]) -> None:
        self._open[key] = (self._child(name, attributes), self.clock.monotonic())

    def _instant_span(self, name: str, attributes: dict[str, Any], status: str = "ok") -> None:
        self._child(name, attributes, status)

    def _close_span(
        self, key: tuple[str, Any], attributes: Mapping[str, Any], *, latency_ms: float | None = None,
        status: str = "ok",
    ) -> None:
        entry = self._open.pop(key, None)
        if entry is None:
            return
        span, started = entry
        span.duration_ms = latency_ms if latency_ms is not None else (self.clock.monotonic() - started) * 1000.0
        span.status = status
        span.attributes.update(attributes)

    def _finish_turn(self, event: TurnFinished) -> None:
        root = self._root
        assert root is not None
        # Spans still open were interrupted (cancellation, harness error).
        for span, started in self._open.values():
            if span is root:
                continue
            span.duration_ms = (self.clock.monotonic() - started) * 1000.0
            span.status = "error"
            span.attributes.setdefault("error", f"unfinished: turn ended with {event.outcome.value}")
        self._open.clear()
        root.duration_ms = event.latency_ms
        root.status = "error" if event.outcome in (TurnOutcome.ERROR, TurnOutcome.CANCELLED) else "ok"
        root.attributes.update({"outcome": event.outcome.value, "steps": event.steps, **usage_attributes(event.usage)})
        if event.detail:
            root.attributes["detail"] = _short(event.detail)
        trace = Trace(root.trace_id, self._session_id,
                      (root, *sorted(self._spans, key=lambda s: s.start_time)))
        self.last_trace = trace
        self._reset()
        self._export(trace)

    def _export(self, trace: Trace) -> None:
        first: Exception | None = None
        for exporter in self.exporters:
            try:
                exporter.export(trace)
            except Exception as exc:  # try every exporter, then report the first failure
                first = first or exc
        if first is not None:
            raise first


class TraceBuilder:
    """Builds one non-turn trace imperatively: `span(...)` context managers for
    timed children, `event(...)` for root events, `finish(...)` to export.
    Times follow the same rule as turns: one wall-clock read, then monotonic offsets."""

    def __init__(self, tracer: Tracer, name: str, session_id: str, attributes: Mapping[str, Any]) -> None:
        self._tracer = tracer
        self._clock = tracer.clock
        self._wall0, self._mono0 = self._clock.wall(), self._clock.monotonic()
        self.session_id = session_id
        self.root = Span(
            trace_id=tracer._new_trace_id(),
            span_id=tracer._new_span_id(),
            parent_span_id=tracer.parent_span_id,
            name=name,
            start_time=self._wall0,
            attributes={**tracer.attributes, "session_id": session_id, **attributes},
        )
        self._spans: list[Span] = []
        self.trace: Trace | None = None

    def _now(self) -> float:
        return self._wall0 + (self._clock.monotonic() - self._mono0)

    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[Span]:
        span = Span(self.root.trace_id, self._tracer._new_span_id(), self.root.span_id, name, self._now(),
                    attributes=dict(attributes))
        self._spans.append(span)
        started = self._clock.monotonic()
        try:
            yield span
        except BaseException as exc:
            span.status = "error"
            span.attributes.setdefault("error", _short(f"{type(exc).__name__}: {exc}"))
            raise
        finally:
            span.duration_ms = (self._clock.monotonic() - started) * 1000.0

    def event(self, name: str, **attributes: Any) -> None:
        self.root.events.append(SpanEvent(name, self._now(), attributes))

    def finish(self, status: str = "ok", **attributes: Any) -> Trace:
        """Close the root and hand the trace to the tracer's exporters (errors propagate)."""
        self.root.duration_ms = (self._clock.monotonic() - self._mono0) * 1000.0
        self.root.status = status
        self.root.attributes.update(attributes)
        self.trace = Trace(self.root.trace_id, self.session_id,
                           (self.root, *sorted(self._spans, key=lambda s: s.start_time)))
        self._tracer._export(self.trace)
        return self.trace
