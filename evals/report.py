"""Markdown report for one eval run, or several side by side (deltas vs the first).

    uv run python -m evals.report                         # the latest run
    uv run python -m evals.report RUN_A RUN_B             # compare (ids, id prefixes or paths)
    uv run python -m evals.report RUN_A RUN_B RUN_C RUN_D --out docs/reports/baseline.md
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from . import RESULTS_DIR
from .analysis import RunMetrics, metrics, task_costs, task_matrix
from .results import Run, load_run, resolve_run


def _pct(v: float | None) -> str:
    return "-" if v is None else f"{v * 100:.1f}%"


def _secs(ms: float | None) -> str:
    return "-" if ms is None else f"{ms / 1000:.1f}s"


def _num(v: float | None, digits: int = 1) -> str:
    return "-" if v is None else f"{v:.{digits}f}"


def _tokens(v: float | None) -> str:
    if v is None:
        return "-"
    return f"{v / 1000:.1f}k" if v >= 1000 else f"{v:.0f}"


def _usd(v: float | None) -> str:
    return "n/a" if v is None else f"${v:.4f}" if v < 1 else f"${v:.2f}"


def _delta_pp(v: float | None, base: float | None) -> str:
    return "" if v is None or base is None else f" ({(v - base) * 100:+.1f}pp)"


def _delta_rel(v: float | None, base: float | None) -> str:
    if v is None or base is None or base == 0:
        return ""
    return f" ({(v - base) / base * 100:+.0f}%)"


def _row(name: str, values: Sequence[str]) -> str:
    return f"| {name} | " + " | ".join(values) + " |"


Getter = Callable[[RunMetrics], float | None]


def _summary(ms: list[RunMetrics], runs: Sequence[Run]) -> list[str]:
    base = ms[0]

    def rel(get: Getter, fmt: Callable[[float | None], str]) -> list[str]:
        return [fmt(get(m)) + ("" if i == 0 else _delta_rel(get(m), get(base))) for i, m in enumerate(ms)]

    def pp(get: Getter) -> list[str]:
        return [_pct(get(m)) + ("" if i == 0 else _delta_pp(get(m), get(base))) for i, m in enumerate(ms)]

    k = "/".join(sorted({str(m.k) for m in ms}))
    lines = [
        "| metric | " + " | ".join(f"`{m.run_id}`" for m in ms) + " |",
        "|---|" + "---:|" * len(ms),
        _row("model", [m.label for m in ms]),
        _row("tasks x attempts", [f"{m.tasks} x {m.k}" for m in ms]),
        _row("**pass@1**", [f"**{v}**" for v in pp(lambda m: m.pass_at_1)]),
        _row(f"pass@k (k={k})", pp(lambda m: m.pass_at_k)),
        _row(f"pass^k (k={k})", pp(lambda m: m.pass_hat_k)),
        _row("avg steps", rel(lambda m: m.avg_steps, _num)),
        _row("avg tokens in / out", [f"{_tokens(m.avg_input_tokens)} / {_tokens(m.avg_output_tokens)}" for m in ms]),
        _row("cache hit rate", [_pct(m.cache_hit_rate) for m in ms]),
        _row("avg cost / attempt", rel(lambda m: m.avg_cost, _usd)),
        _row("total cost (agent + judge)", [f"{_usd(m.total_cost)} + {_usd(m.judge_cost)}" for m in ms]),
        _row("latency P50", rel(lambda m: m.latency_p50_ms, _secs)),
        _row("latency P95", rel(lambda m: m.latency_p95_ms, _secs)),
        _row("TTFT P50", [_secs(m.ttft_p50_ms) for m in ms]),
        _row("tool error rate", [_pct(m.tool_error_rate) for m in ms]),
        _row("peak prompt (avg of max per attempt)", [_tokens(m.avg_peak_input_tokens) for m in ms]),
        _row("compactions / attempt", [_num(m.avg_compactions, 2) for m in ms]),
        _row("attempts with a plan", [_pct(m.plan_rate) for m in ms]),
        _row("reminders / attempt", [_num(m.avg_reminders) for m in ms]),
        _row("offloaded outputs / attempt", [_num(m.avg_offloaded, 2) for m in ms]),
        _row("sub-agents / attempt", [_num(m.avg_subagents, 2) for m in ms]),
        _row("sub-agents' share of cost", [_pct(m.subagent_cost_share) for m in ms]),
        _row("judge", [r.header.judge or "off" for r in runs]),
        _row("commit", [f"{r.header.git.get('commit', '?')}{'+dirty' if r.header.git.get('dirty') else ''}"
                        for r in runs]),
    ]
    return lines


def _by_category(ms: list[RunMetrics]) -> list[str]:
    cats = sorted({c for m in ms for c in m.by_category})
    lines = ["| category | tasks | " + " | ".join(f"`{m.run_id}`" for m in ms) + " |",
             "|---|---:|" + "---:|" * len(ms)]
    for c in cats:
        n = max(m.by_category.get(c, (0.0, 0))[1] for m in ms)
        cells = [_pct(m.by_category[c][0]) if c in m.by_category else "-" for m in ms]
        lines.append(f"| {c} | {n} | " + " | ".join(cells) + " |")
    return lines


def _failures(ms: list[RunMetrics]) -> list[str]:
    kinds = sorted({f for m in ms for f in m.failures}, key=lambda f: -sum(m.failures.get(f, 0) for m in ms))
    if not kinds:
        return ["No failed attempts."]
    lines = ["| failure | " + " | ".join(f"`{m.run_id}`" for m in ms) + " |", "|---|" + "---:|" * len(ms)]
    lines += [f"| {f} | " + " | ".join(str(m.failures.get(f, 0)) for m in ms) + " |" for f in kinds]
    return lines


def _task_diff(runs: Sequence[Run]) -> list[str]:
    rows = [(tid, cat, cells) for tid, cat, cells in task_matrix(runs)
            if len({None if c is None else round(c.rate, 6) for c in cells}) > 1]
    if not rows:
        return ["Every task has the same pass rate in all runs."]
    lines = ["| task | category | " + " | ".join(f"`{r.header.run_id}`" for r in runs) + " |",
             "|---|---|" + "---:|" * len(runs)]
    for tid, cat, cells in rows:
        lines.append(f"| {tid} | {cat} | " + " | ".join(
            "-" if c is None else f"{c.passes}/{c.attempts}" for c in cells) + " |")
    return lines


def _task_costs(runs: Sequence[Run]) -> list[str]:
    """Average agent latency / cost / steps per task in each run, relative to the first run
    (shows which task types a variant speeds up or slows down)."""
    per_run = [task_costs(r) for r in runs]
    ids = sorted({t for m in per_run for t in m})
    head = " | ".join(f"`{r.header.run_id}`" for r in runs)
    lines = [f"Each cell: passed/attempts, avg latency, avg cost, avg steps (+ sub-agents). Runs: {head}", "",
             "| task | " + " | ".join(f"run {i + 1}" for i in range(len(runs))) + " |",
             "|---|" + "---|" * len(runs)]
    for tid in ids:
        base = per_run[0].get(tid)
        cells = []
        for i, m in enumerate(per_run):
            c = m.get(tid)
            if c is None:
                cells.append("-")
                continue
            compare = i > 0 and base is not None
            latency = _secs(c.latency_ms) + (_delta_rel(c.latency_ms, base.latency_ms) if compare else "")
            cost = _usd(c.cost) + (_delta_rel(c.cost, base.cost) if compare else "")
            subs = f" (+{c.subagents:.1f} sub)" if c.subagents else ""
            cells.append(f"{c.passes}/{c.attempts}, {latency}, {cost}, {c.steps:.1f} steps{subs}")
        lines.append(f"| {tid} | " + " | ".join(cells) + " |")
    return lines


def _one_line(text: str, width: int = 140) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 3] + "..."


def _failed_attempts(run: Run, limit: int) -> list[str]:
    failed = sorted((a for a in run.attempts if not a.passed), key=lambda a: (a.task_id, a.attempt))
    if not failed:
        return []
    extra = ""
    if run.path is not None and run.path.parent.resolve() != RESULTS_DIR.resolve():
        extra = f" --results-dir {run.path.parent}"
    lines = [f"### Failed attempts in `{run.header.run_id}` ({len(failed)})", ""]
    for a in failed[:limit]:
        checks = a.failed_checks()
        why = a.error or (f"{checks[0]['check']}: {checks[0].get('detail', '')}" if checks else "")
        lines.append(f"- **{a.key}** `{a.failure}` - {_one_line(why) or '(no detail)'}")
        lines.append(f"  - replay: `uv run python -m evals.replay {run.header.run_id} {a.task_id} "
                     f"--attempt {a.attempt + 1}{extra}`" + (f" - workspace kept at `{a.workspace}`"
                                                            if a.workspace else ""))
    if len(failed) > limit:
        lines.append(f"- ... {len(failed) - limit} more")
    return lines + [""]


def render_markdown(runs: Sequence[Run], *, failures: int = 30, title: str = "Eval report") -> str:
    ms = [metrics(r) for r in runs]
    out = [f"# {title}", "", "## Summary", "", *_summary(ms, runs), "",
           "## Pass@1 by category", "", *_by_category(ms), "",
           "## Failure categories", "", *_failures(ms), ""]
    if len(runs) > 1:
        out += ["## Tasks whose results differ", "", *_task_diff(runs), ""]
        out += ["## Per task: latency and cost", "", *_task_costs(runs), ""]
    if failures > 0:
        sections = [line for r in runs for line in _failed_attempts(r, failures)]
        if sections:
            out += ["## Failed attempts", "", *sections]
    return "\n".join(out).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m evals.report", description="Report or compare eval runs.")
    p.add_argument("runs", nargs="*", help="run ids, id prefixes or result files (default: the latest run)")
    p.add_argument("--results-dir", type=Path, default=RESULTS_DIR)
    p.add_argument("--out", type=Path, help="write the markdown here instead of stdout")
    p.add_argument("--failures", type=int, default=30, help="failed attempts to list per run (0 = none)")
    p.add_argument("--title", default="Eval report")
    args = p.parse_args(argv)
    try:
        runs = [load_run(resolve_run(r, args.results_dir)) for r in (args.runs or [None])]
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    text = render_markdown(runs, failures=args.failures, title=args.title)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
