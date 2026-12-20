"""Pure analysis of finished traces: per-turn statistics and replay timelines.

No IO: callers load traces (and session messages) and render the results.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..domain import Message, ModelPrice, TextBlock, ToolCallBlock, ToolResultBlock, Usage
from .tracing import (
    APPROVAL,
    COMPACTION,
    CONSOLIDATION,
    CONTEXT,
    MEMORY_UPDATE,
    MODEL_CALL,
    SUBAGENT,
    TOOL_CALL,
    TURN,
    Span,
    Trace,
    usage_from,
)

# ------------------------------------------------------------------ prices


def find_price(prices: Mapping[str, ModelPrice], model: str) -> ModelPrice | None:
    """Exact name, then case-insensitive, then the longest key the model name starts with
    (so a dated or suffixed model id still finds its family's price)."""
    if not model:
        return None
    if model in prices:
        return prices[model]
    lowered = {k.lower(): v for k, v in prices.items()}
    name = model.lower()
    if name in lowered:
        return lowered[name]
    matches = [k for k in lowered if name.startswith(k)]
    return lowered[max(matches, key=len)] if matches else None


# ------------------------------------------------------------------ stats


@dataclass(frozen=True, slots=True)
class ModelCallStats:
    step: int
    attempt: int
    model: str
    ok: bool
    stop_reason: str
    latency_ms: float
    ttft_ms: float | None
    usage: Usage
    cost: float | None  # None when the model has no known price


@dataclass(frozen=True, slots=True)
class TurnStats:
    trace_id: str
    session_id: str
    start_time: float
    outcome: str
    steps: int
    duration_ms: float
    ttft_ms: float | None  # turn start -> first streamed token of the turn
    usage: Usage
    cost: float | None
    cost_without_cache: float | None
    model_calls: tuple[ModelCallStats, ...]
    model_ms: float
    tool_ms: float  # wall time of tool execution (parallel calls overlap, so not a sum)
    approval_wait_ms: float
    tool_calls: int
    tool_errors: int  # executed calls that returned an error, plus invalid calls
    tool_denied: int
    approvals: int
    approvals_denied: int
    retries: int
    context_ms: float = 0.0  # context providers (memory recall) before the first model call
    context_items: int = 0  # memories (or other items) injected into the user message
    context_chars: int = 0  # characters those injections added
    compactions: int = 0  # successful compactions in this turn (phase 4)
    compaction_failures: int = 0
    compaction_ms: float = 0.0
    compaction_usage: Usage = field(default_factory=Usage)  # included in `usage` and `cost`
    reminders: int = 0  # <system-reminder> blocks added to user messages
    offloaded: int = 0  # tool outputs a hook replaced with a preview + file path
    offloaded_chars: int = 0  # characters kept out of the context that way
    # Sub-agents started by this turn (phase 6), each a TurnStats of its own subtree. Their
    # usage is already in `usage` (charged to the turn) and their cost in `cost`; the
    # per-step fields above (model_calls, model_ms, tool_*) cover this agent only.
    subagents: tuple[TurnStats, ...] = ()

    @property
    def subagent_usage(self) -> Usage:
        return sum((s.usage for s in self.subagents), Usage())

    @property
    def subagent_cost(self) -> float | None:
        costs = [s.cost for s in self.subagents]
        return None if any(c is None for c in costs) else sum(c or 0.0 for c in costs)

    @property
    def subagent_ms(self) -> float:
        """Wall time during which at least one sub-agent ran."""
        return _union_ms(_Interval(s.start_time, s.duration_ms) for s in self.subagents)

    @property
    def subagent_count(self) -> int:
        """Sub-agents at every depth."""
        return sum(1 + s.subagent_count for s in self.subagents)

    def all_model_calls(self) -> list[ModelCallStats]:
        return [*self.model_calls, *(c for s in self.subagents for c in s.all_model_calls())]


@dataclass(frozen=True, slots=True)
class _Interval:
    start_time: float
    duration_ms: float

    @property
    def end_time(self) -> float:
        return self.start_time + self.duration_ms / 1000.0


def _union_ms(spans: Iterable[Span | _Interval]) -> float:
    """Total wall time covered by possibly-overlapping spans."""
    total, end = 0.0, float("-inf")
    for s in sorted(spans, key=lambda s: s.start_time):
        start, stop = s.start_time, s.end_time
        if stop <= end:
            continue
        total += stop - max(start, end)
        end = stop
    return total * 1000.0


def turn_stats(trace: Trace, prices: Mapping[str, ModelPrice]) -> TurnStats:
    root = trace.root
    calls: list[ModelCallStats] = []
    cost: float | None = 0.0
    no_cache: float | None = 0.0
    ttft: float | None = None
    compactions = trace.children(COMPACTION)
    compaction_usage = Usage()
    for span in compactions:
        usage = usage_from(span.attributes)
        compaction_usage = compaction_usage + usage
        price = find_price(prices, str(span.attributes.get("model", "")))
        if price is None and usage.input_tokens + usage.output_tokens:
            cost = no_cache = None
        elif price is not None and cost is not None and no_cache is not None:
            cost += price.cost(usage)
            no_cache += price.cost_without_cache(usage)
    for span in trace.children(MODEL_CALL):
        a = span.attributes
        usage = usage_from(a)
        price = find_price(prices, str(a.get("model", "")))
        call_cost = price.cost(usage) if price else None
        if price is None and usage.input_tokens + usage.output_tokens:
            cost = no_cache = None
        elif price is not None and cost is not None and no_cache is not None:
            cost += call_cost or 0.0
            no_cache += price.cost_without_cache(usage)
        span_ttft = a.get("ttft_ms")
        if ttft is None and span_ttft is not None:
            ttft = (span.start_time - root.start_time) * 1000.0 + float(span_ttft)
        calls.append(ModelCallStats(
            step=int(a.get("step", 0)), attempt=int(a.get("attempt", 0)), model=str(a.get("model", "")),
            ok=span.status == "ok", stop_reason=str(a.get("stop_reason", "")), latency_ms=span.duration_ms,
            ttft_ms=None if span_ttft is None else float(span_ttft), usage=usage, cost=call_cost,
        ))
    subagents = tuple(turn_stats(trace.subtree(s), prices) for s in trace.subagents())
    for sub in subagents:
        cost = None if cost is None or sub.cost is None else cost + sub.cost
        no_cache = None if no_cache is None or sub.cost_without_cache is None else no_cache + sub.cost_without_cache
    tools = trace.children(TOOL_CALL)
    approvals = trace.children(APPROVAL)
    contexts = trace.children(CONTEXT)
    executed = [t for t in tools if t.attributes.get("outcome") in ("ok", "error")]
    return TurnStats(
        trace_id=trace.trace_id,
        session_id=trace.session_id,
        start_time=root.start_time,
        outcome=str(root.attributes.get("outcome", "")),
        steps=int(root.attributes.get("steps", 0)),
        duration_ms=root.duration_ms,
        ttft_ms=ttft,
        usage=usage_from(root.attributes),
        cost=cost,
        cost_without_cache=no_cache,
        model_calls=tuple(calls),
        model_ms=sum(c.latency_ms for c in calls),
        tool_ms=_union_ms(executed),
        approval_wait_ms=sum(s.duration_ms for s in approvals),
        tool_calls=len(tools),
        tool_errors=sum(1 for t in tools if t.attributes.get("outcome") in ("error", "invalid")),
        tool_denied=sum(1 for t in tools if t.attributes.get("outcome") == "denied"),
        approvals=len(approvals),
        approvals_denied=sum(1 for s in approvals if s.attributes.get("allowed") is False),
        retries=sum(1 for e in root.events if e.name == "retry"),
        context_ms=sum(c.duration_ms for c in contexts),
        context_items=sum(int(c.attributes.get("items", 0)) for c in contexts),
        context_chars=sum(int(c.attributes.get("chars", 0)) for c in contexts),
        compactions=sum(1 for c in compactions if c.status == "ok"),
        compaction_failures=sum(1 for c in compactions if c.status != "ok"),
        compaction_ms=sum(c.duration_ms for c in compactions),
        compaction_usage=compaction_usage,
        reminders=sum(1 for e in root.events if e.name == "reminder"),
        offloaded=sum(1 for t in executed if "raw_chars" in t.attributes),
        offloaded_chars=sum(max(0, int(t.attributes["raw_chars"]) - int(t.attributes.get("output_chars", 0)))
                            for t in executed if "raw_chars" in t.attributes),
        subagents=subagents,
    )


@dataclass(frozen=True, slots=True)
class StepCache:
    """Prompt-cache totals over all successful model calls at one step index."""

    calls: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0

    @property
    def hit_rate(self) -> float:
        return self.cache_read_tokens / self.input_tokens if self.input_tokens else 0.0


def _ratio(n: int, d: int) -> float | None:
    return n / d if d else None


@dataclass(frozen=True, slots=True)
class UpkeepStats:
    """One background memory trace (phase 3b): an update after a turn, or a consolidation."""

    trace_id: str
    kind: str  # "memory_update" | "memory_consolidation"
    start_time: float
    duration_ms: float
    status: str
    message_index: int  # the turn it followed (-1 for consolidation)
    usage: Usage
    cost: float | None
    candidates: int = 0
    dropped: int = 0
    added: int = 0
    updated: int = 0
    deleted: int = 0
    noop: int = 0
    merged: int = 0


def split_traces(traces: Iterable[Trace]) -> tuple[list[Trace], list[Trace]]:
    """(turn traces, memory upkeep traces), each oldest first; other kinds are dropped."""
    ordered = sorted(traces, key=lambda t: t.root.start_time)
    return ([t for t in ordered if t.root.name == TURN],
            [t for t in ordered if t.root.name in (MEMORY_UPDATE, CONSOLIDATION)])


def upkeep_stats(trace: Trace, prices: Mapping[str, ModelPrice]) -> UpkeepStats:
    a = trace.root.attributes
    cost: float | None = 0.0
    for span in trace.children():
        usage = usage_from(span.attributes)
        if not usage.input_tokens + usage.output_tokens:
            continue
        price = find_price(prices, str(span.attributes.get("model", "")))
        cost = None if price is None or cost is None else cost + price.cost(usage)
    return UpkeepStats(
        trace_id=trace.trace_id, kind=trace.root.name, start_time=trace.root.start_time,
        duration_ms=trace.root.duration_ms, status=trace.root.status,
        message_index=int(a.get("message_index", -1)), usage=usage_from(a), cost=cost,
        candidates=int(a.get("candidates", 0)), dropped=int(a.get("dropped", 0)), added=int(a.get("add", 0)),
        updated=int(a.get("update", 0)), deleted=int(a.get("delete", 0)), noop=int(a.get("noop", 0)),
        merged=int(a.get("merged", 0)),
    )


@dataclass(frozen=True, slots=True)
class Report:
    turns: tuple[TurnStats, ...]
    unpriced_models: tuple[str, ...] = field(default=())
    upkeep: tuple[UpkeepStats, ...] = field(default=())  # background memory work (phase 3b)

    @property
    def upkeep_usage(self) -> Usage:
        total = Usage()
        for u in self.upkeep:
            total = total + u.usage
        return total

    @property
    def upkeep_cost(self) -> float | None:
        costs = [u.cost for u in self.upkeep]
        return None if any(c is None for c in costs) else sum(c for c in costs if c is not None)

    @property
    def usage(self) -> Usage:
        total = Usage()
        for t in self.turns:
            total = total + t.usage
        return total

    @property
    def cost(self) -> float | None:
        costs = [t.cost for t in self.turns]
        return None if any(c is None for c in costs) else sum(c for c in costs if c is not None)

    @property
    def cost_without_cache(self) -> float | None:
        costs = [t.cost_without_cache for t in self.turns]
        return None if any(c is None for c in costs) else sum(c for c in costs if c is not None)

    @property
    def tool_error_rate(self) -> float | None:
        return _ratio(sum(t.tool_errors for t in self.turns), sum(t.tool_calls for t in self.turns))

    @property
    def approval_denial_rate(self) -> float | None:
        return _ratio(sum(t.approvals_denied for t in self.turns), sum(t.approvals for t in self.turns))

    @property
    def tool_denial_rate(self) -> float | None:
        return _ratio(sum(t.tool_denied for t in self.turns), sum(t.tool_calls for t in self.turns))

    def cache_by_step(self) -> dict[int, StepCache]:
        """Cache hit rate by step index within a turn - shows whether step 2+ reuse the prefix."""
        out: dict[int, StepCache] = {}
        for t in self.turns:
            for c in t.model_calls:
                if not c.ok:
                    continue
                s = out.get(c.step, StepCache())
                out[c.step] = StepCache(s.calls + 1, s.input_tokens + c.usage.input_tokens,
                                        s.cache_read_tokens + c.usage.cache_read_tokens)
        return dict(sorted(out.items()))


def summarize(traces: Iterable[Trace], prices: Mapping[str, ModelPrice]) -> Report:
    turn_traces, upkeep_traces = split_traces(traces)
    turns = tuple(turn_stats(t, prices) for t in turn_traces)
    unpriced = {c.model or "(unknown)" for t in turns for c in t.all_model_calls()
                if c.cost is None and c.usage.input_tokens + c.usage.output_tokens}
    for t in upkeep_traces:
        for span in t.children():
            u = usage_from(span.attributes)
            if u.input_tokens + u.output_tokens and find_price(prices, str(span.attributes.get("model", ""))) is None:
                unpriced.add(str(span.attributes.get("model", "")) or "(unknown)")
    return Report(turns, tuple(sorted(unpriced)), tuple(upkeep_stats(t, prices) for t in upkeep_traces))


# --------------------------------------------------------------- timeline


@dataclass(frozen=True, slots=True)
class TimelineEntry:
    offset_ms: float  # from the turn start
    duration_ms: float
    kind: str  # "user" | "context" | "model_call" | "retry" | "approval" | "tool_call" | "subagent" | "notice" | "end"
    title: str
    status: str = "ok"
    details: tuple[str, ...] = ()


def _text(message: Message) -> str:
    return "".join(b.text for b in message.blocks if isinstance(b, TextBlock))


def _prompt(message: Message) -> str:
    """The user's own words: the first text block (context providers append theirs after it)."""
    return next((b.text for b in message.blocks if isinstance(b, TextBlock)), "")


def _clip(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 3] + "..."


def _turn_messages(messages: Sequence[Message], start: int) -> list[Message]:
    """The turn's messages: from its user prompt up to the next plain user prompt."""
    out = list(messages[start:start + 1])
    for m in messages[start + 1:]:
        if m.role == "user" and not any(isinstance(b, ToolResultBlock) for b in m.blocks):
            break
        out.append(m)
    return out


def build_timeline(trace: Trace, messages: Sequence[Message] = (), *, width: int = 160) -> list[TimelineEntry]:
    """Interleave a turn's spans with the session messages they produced.

    Successful model calls are matched to the turn's assistant messages in order
    (a refused reply is never appended, so it is skipped); tool spans are matched
    to tool calls and results by call id.
    """
    root = trace.root
    index = int(root.attributes.get("message_index", -1))
    turn = _turn_messages(messages, index) if 0 <= index < len(messages) else []
    replies = [m for m in turn if m.role == "assistant"]
    tool_inputs: dict[str, Any] = {}
    tool_results: dict[str, ToolResultBlock] = {}
    for m in turn:
        for b in m.blocks:
            if isinstance(b, ToolCallBlock):
                tool_inputs[b.id] = b.input if b.input is not None else b.parse_error
            elif isinstance(b, ToolResultBlock):
                tool_results[b.call_id] = b

    def offset(t: float) -> float:
        return (t - root.start_time) * 1000.0

    entries: list[TimelineEntry] = []
    if turn:
        entries.append(TimelineEntry(0.0, 0.0, "user", "user prompt", details=(_clip(_prompt(turn[0]), width),)))
    for span in trace.children():
        a = span.attributes
        if span.name == MODEL_CALL:
            title = f"model_call step {a.get('step')}"
            if a.get("attempt"):
                title += f" (retry {a.get('attempt')})"
            details: list[str] = [f"model {a.get('model', '?')}"]
            if span.status == "ok":
                u = usage_from(a)
                ttft = a.get("ttft_ms")
                details.append(
                    f"stop {a.get('stop_reason')}, ttft {'-' if ttft is None else f'{float(ttft):.0f}ms'}, "
                    f"in {u.input_tokens} (cache read {u.cache_read_tokens}, write {u.cache_write_tokens}), "
                    f"out {u.output_tokens}"
                )
                if a.get("stop_reason") != "refusal" and replies:
                    reply = replies.pop(0)
                    if text := _text(reply).strip():
                        details.append("text: " + _clip(text, width))
                    for b in reply.blocks:
                        if isinstance(b, ToolCallBlock):
                            details.append(f"calls {b.name} [{b.id}]")
            else:
                details.append("error: " + str(a.get("error", "")))
            entries.append(TimelineEntry(offset(span.start_time), span.duration_ms, MODEL_CALL, title,
                                         span.status, tuple(details)))
        elif span.name == TOOL_CALL:
            call_id = str(a.get("call_id", ""))
            details = []
            if call_id in tool_inputs:
                details.append("input: " + _clip(str(tool_inputs[call_id]), width))
            result = tool_results.get(call_id)
            if "raw_chars" in a:
                details.append(f"output {a['raw_chars']} chars, {a.get('output_chars', 0)} sent to the model")
            if result is not None:
                details.append(("error: " if result.is_error else "result: ") + _clip(result.content, width))
            elif a.get("error"):
                details.append("error: " + str(a.get("error")))
            entries.append(TimelineEntry(offset(span.start_time), span.duration_ms, TOOL_CALL,
                                         f"tool_call {a.get('tool')} -> {a.get('outcome', '?')}",
                                         span.status, tuple(details)))
        elif span.name == CONTEXT:
            details = []
            if a.get("item_ids"):
                details.append("ids: " + ", ".join(str(i) for i in a["item_ids"]))
            if a.get("error"):
                details.append("error: " + str(a["error"]))
            elif a.get("chars"):
                details.append(f"added {a['chars']} chars to the user message")
            entries.append(TimelineEntry(offset(span.start_time), span.duration_ms, CONTEXT,
                                         f"context {a.get('source', '?')} -> {a.get('items', 0)} item(s)",
                                         span.status, tuple(details)))
        elif span.name == COMPACTION:
            if a.get("error"):
                details = ["error: " + str(a["error"])]
                title = f"compaction ({a.get('reason', '?')}) failed"
            else:
                details = [
                    f"est. {a.get('tokens_before', 0)} -> {a.get('tokens_after', 0)} tokens; folded "
                    f"{a.get('summarized', 0)} message(s), kept {a.get('kept', 0)}; summary "
                    f"{a.get('summary_chars', 0)} chars ({a.get('mode', '?')} mode)",
                    f"model {a.get('model', '?')}, in {a.get('input_tokens', 0)}, out {a.get('output_tokens', 0)}; "
                    "the next request misses the prompt cache",
                ]
                title = f"compaction ({a.get('reason', '?')}) -> checkpoint at message {a.get('upto')}"
            entries.append(TimelineEntry(offset(span.start_time), span.duration_ms, COMPACTION, title,
                                         span.status, tuple(details)))
        elif span.name == APPROVAL:
            verdict = "allowed" if a.get("allowed") else "denied"
            entries.append(TimelineEntry(offset(span.start_time), span.duration_ms, APPROVAL,
                                         f"approval {a.get('tool')} -> {verdict}"))
    for span in trace.subagents():
        entries.append(_subagent_entry(trace.subtree(span), offset(span.start_time), tool_inputs, width))
    for event in root.events:
        e = event.attributes
        if event.name == "retry":
            entries.append(TimelineEntry(offset(event.time), float(e.get("delay_s", 0)) * 1000.0, "retry",
                                         f"retry {e.get('attempt')} after backoff", "error",
                                         (str(e.get("error", "")),)))
        elif event.name == "reminder":
            entries.append(TimelineEntry(offset(event.time), 0.0, "reminder",
                                         f"reminder {e.get('source', '?')} ({e.get('chars', 0)} chars)"))
        else:
            entries.append(TimelineEntry(offset(event.time), 0.0, event.name, event.name,
                                         details=(str(e.get("message", "")),)))
    entries.sort(key=lambda e: e.offset_ms)  # stable: spans keep their order on ties
    entries.append(TimelineEntry(root.duration_ms, 0.0, "end", f"turn {root.attributes.get('outcome', '?')}",
                                 root.status, (f"{root.attributes.get('steps', 0)} step(s)",)))
    return entries


def _subagent_entry(sub: Trace, offset_ms: float, tool_inputs: Mapping[str, Any], width: int) -> TimelineEntry:
    """One line for a sub-agent's whole turn: task, outcome, usage and the tools it used."""
    root = sub.root
    a = root.attributes
    u = usage_from(a)
    details: list[str] = []
    task = tool_inputs.get(str(a.get("call_id", "")))
    if isinstance(task, Mapping) and task.get("task"):
        details.append("task: " + _clip(str(task["task"]), width))
    calls = [s for s in sub.children(MODEL_CALL) if s.status == "ok"]
    details.append(f"{a.get('steps', 0)} step(s), {len(calls)} model call(s), in {u.input_tokens} "
                   f"(cache read {u.cache_read_tokens}), out {u.output_tokens}")
    tools = Counter(str(s.attributes.get("tool", "?")) for s in sub.children(TOOL_CALL))
    if tools:
        details.append("tools: " + ", ".join(f"{name} x{n}" for name, n in sorted(tools.items())))
    nested = sub.subagents()
    if nested:
        details.append("its sub-agents: " + ", ".join(
            f"{s.attributes.get('agent_id', '?')} -> {s.attributes.get('outcome', '?')}" for s in nested))
    if a.get("detail"):
        details.append("detail: " + str(a["detail"]))
    title = f"subagent {a.get('agent_id', '?')} ({a.get('role', '?')}) -> {a.get('outcome', '?')}"
    return TimelineEntry(offset_ms, root.duration_ms, SUBAGENT, title, root.status, tuple(details))


def build_upkeep_timeline(trace: Trace) -> list[TimelineEntry]:
    """A memory update / consolidation trace as a timeline: the LLM calls and,
    for audit, every dropped candidate and every decision with its reason."""
    root = trace.root

    def offset(t: float) -> float:
        return (t - root.start_time) * 1000.0

    entries: list[TimelineEntry] = []
    for span in trace.children():
        a = span.attributes
        u = usage_from(a)
        details = [f"model {a.get('model', '?')}, in {u.input_tokens}, out {u.output_tokens}"]
        if a.get("error"):
            details.append("error: " + str(a["error"]))
        entries.append(TimelineEntry(offset(span.start_time), span.duration_ms, span.name, f"llm {span.name}",
                                     span.status, tuple(details)))
    for event in root.events:
        e = event.attributes
        if event.name == "dropped":
            title, details = f"dropped candidate {e.get('candidate')}", (str(e.get("content", "")),
                                                                         f"reason: {e.get('reason', '')}")
        elif event.name == "decision":
            arrow = " -> ".join(str(x) for x in (e.get("target"), e.get("memory_id")) if x)
            title = f"{e.get('op')} candidate {e.get('candidate')}" + (f"  [{arrow}]" if arrow else "")
            details = (str(e.get("content", "")), f"reason: {e.get('reason', '')}",
                       *((f"error: {e['error']}",) if e.get("error") else ()))
        elif event.name in ("merged", "merge_failed"):
            title = f"{event.name} {', '.join(e.get('ids', []))}"
            if e.get("memory_id"):
                title += f" -> {e['memory_id']}"
            details = tuple(str(e[k]) for k in ("reason", "error") if e.get(k))
        else:
            title, details = event.name, tuple(f"{k}: {v}" for k, v in e.items())
        entries.append(TimelineEntry(offset(event.time), 0.0, event.name, title,
                                     "error" if e.get("error") else "ok", details))
    entries.sort(key=lambda x: x.offset_ms)
    a = root.attributes
    summary = (f"{a.get('candidates', 0)} candidate(s), dropped {a.get('dropped', 0)}, add {a.get('add', 0)}, "
               f"update {a.get('update', 0)}, delete {a.get('delete', 0)}, noop {a.get('noop', 0)}"
               if root.name == MEMORY_UPDATE else f"merged {a.get('merged', 0)} group(s)")
    entries.append(TimelineEntry(root.duration_ms, 0.0, "end", f"{root.name} {root.status}", root.status,
                                 (summary, *((f"error: {a['error']}",) if a.get("error") else ()))))
    return entries
