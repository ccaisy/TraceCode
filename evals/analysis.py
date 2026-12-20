"""Pure aggregation of eval runs: success metrics, cost, latency, failure categories.

pass@1  mean over tasks of (passes / attempts) - the expected single-try success rate.
pass@k  probability that at least one of k attempts passes (unbiased estimator, Chen et al. 2021).
pass^k  probability that all k attempts pass (tau-bench) - consistency, not luck.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from .results import AttemptRecord, Run


def percentile(values: Iterable[float], q: float) -> float | None:
    """Linear-interpolated percentile (q in 0..100); None for no values."""
    data = sorted(values)
    if not data:
        return None
    pos = (len(data) - 1) * q / 100.0
    lo, hi = math.floor(pos), math.ceil(pos)
    return data[lo] + (data[hi] - data[lo]) * (pos - lo)


def pass_at_k(n: int, c: int, k: int) -> float:
    """P(at least one of k samples passes) given c passes out of n attempts."""
    k = min(k, n)
    if n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


def pass_hat_k(n: int, c: int, k: int) -> float:
    """P(all k samples pass) given c passes out of n attempts."""
    k = min(k, n)
    return math.comb(c, k) / math.comb(n, k) if n else 0.0


@dataclass(frozen=True, slots=True)
class TaskResult:
    task_id: str
    category: str
    attempts: int
    passes: int

    @property
    def rate(self) -> float:
        return self.passes / self.attempts if self.attempts else 0.0


def by_task(attempts: Iterable[AttemptRecord]) -> dict[str, TaskResult]:
    out: dict[str, TaskResult] = {}
    for a in attempts:
        r = out.get(a.task_id, TaskResult(a.task_id, a.category, 0, 0))
        out[a.task_id] = TaskResult(r.task_id, r.category, r.attempts + 1, r.passes + int(a.passed))
    return dict(sorted(out.items()))


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _sum_or_none(values: Iterable[float | None]) -> float | None:
    total = 0.0
    for v in values:
        if v is None:
            return None
        total += v
    return total


@dataclass(frozen=True)
class RunMetrics:
    run_id: str
    label: str
    tasks: int
    attempts: int
    k: int
    pass_at_1: float
    pass_at_k: float
    pass_hat_k: float
    avg_steps: float | None
    avg_input_tokens: float | None
    avg_output_tokens: float | None
    cache_hit_rate: float | None
    avg_cost: float | None  # agent cost per attempt
    total_cost: float | None
    judge_cost: float | None
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    ttft_p50_ms: float | None
    tool_error_rate: float | None
    avg_compactions: float | None = None  # phase 4
    avg_peak_input_tokens: float | None = None
    plan_rate: float | None = None  # share of attempts that wrote a plan
    avg_reminders: float | None = None
    avg_offloaded: float | None = None
    avg_subagents: float | None = None  # phase 6
    subagent_cost_share: float | None = None  # sub-agents' share of the agent cost
    wall_p50_ms: float | None = None  # setup + agent + checks of one attempt
    failures: dict[str, int] = field(default_factory=dict)
    by_category: dict[str, tuple[float, int]] = field(default_factory=dict)  # category -> (pass@1, tasks)


def _pass_at_1(results: Iterable[TaskResult]) -> float:
    rates = [r.rate for r in results]
    return sum(rates) / len(rates) if rates else 0.0


def _share(part: float | None, whole: float | None) -> float | None:
    return part / whole if part is not None and whole else None


@dataclass(frozen=True, slots=True)
class TaskCosts:
    """Per-task averages over a run's attempts (phase 6 compares them across variants)."""

    task_id: str
    attempts: int
    passes: int
    latency_ms: float
    cost: float | None
    steps: float
    subagents: float


def task_costs(run: Run) -> dict[str, TaskCosts]:
    groups: dict[str, list[AttemptRecord]] = {}
    for a in run.attempts:
        groups.setdefault(a.task_id, []).append(a)
    out = {}
    for tid, xs in sorted(groups.items()):
        total = _sum_or_none(a.cost for a in xs)
        out[tid] = TaskCosts(tid, len(xs), sum(a.passed for a in xs), sum(a.latency_ms for a in xs) / len(xs),
                             None if total is None else total / len(xs), sum(a.steps for a in xs) / len(xs),
                             sum(a.subagents for a in xs) / len(xs))
    return out


def metrics(run: Run) -> RunMetrics:
    attempts = run.attempts
    tasks = by_task(attempts)
    k = max(1, run.header.repeat)
    n_tasks = len(tasks) or 1
    total_cost = _sum_or_none(a.cost for a in attempts)
    input_tokens = sum(a.input_tokens for a in attempts)
    tool_calls = sum(a.tool_calls for a in attempts)
    categories: dict[str, list[TaskResult]] = {}
    for t in tasks.values():
        categories.setdefault(t.category, []).append(t)
    return RunMetrics(
        run_id=run.header.run_id,
        label=run.header.label,
        tasks=len(tasks),
        attempts=len(attempts),
        k=k,
        pass_at_1=_pass_at_1(tasks.values()),
        pass_at_k=sum(pass_at_k(t.attempts, t.passes, k) for t in tasks.values()) / n_tasks,
        pass_hat_k=sum(pass_hat_k(t.attempts, t.passes, k) for t in tasks.values()) / n_tasks,
        avg_steps=_mean([a.steps for a in attempts]),
        avg_input_tokens=_mean([a.input_tokens for a in attempts]),
        avg_output_tokens=_mean([a.output_tokens for a in attempts]),
        cache_hit_rate=sum(a.cache_read_tokens for a in attempts) / input_tokens if input_tokens else None,
        avg_cost=None if total_cost is None or not attempts else total_cost / len(attempts),
        total_cost=total_cost,
        judge_cost=_sum_or_none(a.judge_cost for a in attempts),
        latency_p50_ms=percentile([a.latency_ms for a in attempts], 50),
        latency_p95_ms=percentile([a.latency_ms for a in attempts], 95),
        ttft_p50_ms=percentile([a.ttft_ms for a in attempts if a.ttft_ms is not None], 50),
        tool_error_rate=sum(a.tool_errors for a in attempts) / tool_calls if tool_calls else None,
        avg_compactions=_mean([a.compactions for a in attempts]),
        avg_peak_input_tokens=_mean([a.peak_input_tokens for a in attempts]),
        plan_rate=_mean([float(a.plan_writes > 0) for a in attempts]),
        avg_reminders=_mean([a.reminders for a in attempts]),
        avg_offloaded=_mean([a.offloaded for a in attempts]),
        avg_subagents=_mean([a.subagents for a in attempts]),
        subagent_cost_share=_share(_sum_or_none(a.subagent_cost for a in attempts), total_cost),
        wall_p50_ms=percentile([a.wall_ms for a in attempts], 50),
        failures=dict(Counter(a.failure for a in attempts if a.failure).most_common()),
        by_category={c: (_pass_at_1(rs), len(rs)) for c, rs in sorted(categories.items())},
    )


def task_matrix(runs: Sequence[Run]) -> list[tuple[str, str, list[TaskResult | None]]]:
    """(task id, category, result in each run or None) for every task seen in any run."""
    per_run = [by_task(r.attempts) for r in runs]
    ids = sorted({t for m in per_run for t in m})
    rows = []
    for tid in ids:
        cells = [m.get(tid) for m in per_run]
        category = next(c.category for c in cells if c is not None)
        rows.append((tid, category, cells))
    return rows
