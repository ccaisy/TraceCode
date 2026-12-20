"""Plain-text rendering of trace reports and replay timelines."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from ...application.trace_analysis import Report, TimelineEntry
from ...domain import Usage


def _ms(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value / 1000:.2f}s" if value >= 1000 else f"{value:.0f}ms"


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.1f}%"


def _usd(value: float | None) -> str:
    return "n/a" if value is None else f"${value:.4f}"


def format_report(report: Report, *, per_step: bool = False) -> str:
    if not report.turns:
        return "(no traced turns yet)"
    lines = [
        f"{'#':>3}  {'started':16}  {'outcome':16} {'steps':>5} {'ttft':>7} {'total':>8} "
        f"{'model':>8} {'tools':>8} {'wait':>7} {'in':>8} {'cache%':>6} {'out':>7} {'cost':>9} {'tool err':>8}",
    ]
    for i, t in enumerate(report.turns, start=1):
        started = datetime.fromtimestamp(t.start_time).strftime("%Y-%m-%d %H:%M")
        errs = f"{t.tool_errors}/{t.tool_calls}" if t.tool_calls else "-"
        lines.append(
            f"{i:>3}  {started:16}  {t.outcome:16} {t.steps:>5} {_ms(t.ttft_ms):>7} {_ms(t.duration_ms):>8} "
            f"{_ms(t.model_ms):>8} {_ms(t.tool_ms):>8} {_ms(t.approval_wait_ms):>7} {t.usage.input_tokens:>8} "
            f"{_pct(t.usage.cache_hit_rate if t.usage.input_tokens else None):>6} {t.usage.output_tokens:>7} "
            f"{_usd(t.cost):>9} {errs:>8}"
        )
        if per_step:
            for c in t.model_calls:
                status = c.stop_reason if c.ok else "error"
                lines.append(
                    f"       step {c.step}{'.' + str(c.attempt) if c.attempt else '':<3} {c.model:22} {status:12} "
                    f"ttft {_ms(c.ttft_ms):>7}  latency {_ms(c.latency_ms):>8}  in {c.usage.input_tokens:>7} "
                    f"cache read {c.usage.cache_read_tokens:>7} write {c.usage.cache_write_tokens:>6} "
                    f"({_pct(c.usage.cache_hit_rate if c.usage.input_tokens else None)})  "
                    f"out {c.usage.output_tokens:>6}  {_usd(c.cost)}"
                )

    u = report.usage
    turns = report.turns
    ttfts = [t.ttft_ms for t in turns if t.ttft_ms is not None]
    lines += [
        "",
        f"turns {len(turns)}   steps {sum(t.steps for t in turns)}   retries {sum(t.retries for t in turns)}   "
        f"avg ttft {_ms(sum(ttfts) / len(ttfts) if ttfts else None)}   "
        f"avg turn {_ms(sum(t.duration_ms for t in turns) / len(turns))}",
        f"tokens in {u.input_tokens} (cache read {u.cache_read_tokens}, write {u.cache_write_tokens}, "
        f"hit rate {_pct(u.cache_hit_rate if u.input_tokens else None)})   out {u.output_tokens}",
    ]
    cost, no_cache = report.cost, report.cost_without_cache
    saved = ""
    if cost is not None and no_cache:
        saved = f"   (without cache {_usd(no_cache)}, saved {_pct(1 - cost / no_cache)})"
    lines.append(f"estimated cost {_usd(cost)}{saved}")
    if report.unpriced_models:
        lines.append(f"  no price for: {', '.join(report.unpriced_models)} (add them under 'pricing' in settings.json)")
    lines.append(
        f"tool calls {sum(t.tool_calls for t in turns)}   error rate {_pct(report.tool_error_rate)}   "
        f"denied {_pct(report.tool_denial_rate)}   approvals {sum(t.approvals for t in turns)} "
        f"(declined {_pct(report.approval_denial_rate)})"
    )
    if report.upkeep:
        updates = [x for x in report.upkeep if x.kind == "memory_update"]
        merges = [x for x in report.upkeep if x.kind != "memory_update"]
        mu = report.upkeep_usage
        share = ""
        if report.upkeep_cost is not None and cost:
            share = f" (+{_pct(report.upkeep_cost / cost)} on top of the turns)"
        lines.append(
            f"memory upkeep   {len(updates)} update(s): {sum(x.candidates for x in updates)} candidate(s), "
            f"dropped {sum(x.dropped for x in updates)}, add {sum(x.added for x in updates)}, "
            f"update {sum(x.updated for x in updates)}, delete {sum(x.deleted for x in updates)}, "
            f"noop {sum(x.noop for x in updates)}; {len(merges)} consolidation(s), "
            f"merged {sum(x.merged for x in merges)}   errors {sum(x.status == 'error' for x in report.upkeep)}"
        )
        lines.append(f"                tokens in {mu.input_tokens} / out {mu.output_tokens}   "
                     f"cost {_usd(report.upkeep_cost)}{share}")
    compactions = sum(t.compactions for t in turns)
    failures = sum(t.compaction_failures for t in turns)
    reminders = sum(t.reminders for t in turns)
    offloaded = sum(t.offloaded for t in turns)
    if compactions or failures or reminders or offloaded:
        cu = Usage()
        for t in turns:
            cu = cu + t.compaction_usage
        lines.append(
            f"context   compactions {compactions} (failed {failures}, {_ms(sum(t.compaction_ms for t in turns))}, "
            f"tokens in {cu.input_tokens} / out {cu.output_tokens})   reminders {reminders}   "
            f"offloaded outputs {offloaded} ({sum(t.offloaded_chars for t in turns):,} chars kept out)"
        )
    subagents = sum(t.subagent_count for t in turns)
    if subagents:
        su = sum((t.subagent_usage for t in turns), Usage())
        sub_costs = [t.subagent_cost for t in turns if t.subagents]
        sub_cost = None if any(c is None for c in sub_costs) else sum(c or 0.0 for c in sub_costs)
        share = f" ({_pct(sub_cost / cost)} of the cost)" if sub_cost is not None and cost else ""
        lines.append(
            f"sub-agents   {subagents} started in {sum(1 for t in turns if t.subagents)} turn(s), "
            f"running {_ms(sum(t.subagent_ms for t in turns))}   tokens in {su.input_tokens} / out {su.output_tokens}"
            f"   cost {_usd(sub_cost)}{share}"
        )
    by_step = report.cache_by_step()
    if by_step:
        cells = [f"step {s}: {_pct(c.hit_rate if c.input_tokens else None)} (n={c.calls})" for s, c in by_step.items()]
        lines.append("cache hit by step   " + "   ".join(cells[:8]) + ("   ..." if len(cells) > 8 else ""))
    return "\n".join(lines)


_MARK = {"ok": " ", "error": "!"}


def format_timeline(entries: Sequence[TimelineEntry]) -> str:
    lines = []
    for e in entries:
        duration = f"{_ms(e.duration_ms):>8}" if e.duration_ms else " " * 8
        lines.append(f"{_MARK.get(e.status, ' ')} +{_ms(e.offset_ms):>8} {duration}  {e.title}")
        lines.extend(f"{'':22}{d}" for d in e.details if d)
    return "\n".join(lines)
