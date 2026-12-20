"""Memory eval metrics and markdown report (pure over the result files).

    uv run python -m evals.memory.report RUN [RUN ...] [--retrieval FILE.json] [--details VARIANT]

Metric definitions (per variant label):

- QA accuracy: probes whose answer passes every answer check.
- Extraction recall: expected memories (status active / superseded / retracted) that
  exist in the final store with any status; state accuracy: expected status reached
  (for "inactive": no active memory matches - the old fact was replaced or retracted).
- Precision (lower bound): stored memories matching an expected or allowed pattern,
  over all stored memories; unmatched ones are listed for manual review.
- Forbidden: memories matching a forbid pattern (chit-chat, one-off instructions,
  assistant advice, secrets, text injected through a tool result).
- Delivery recall: probes whose relevant memory existed before the turn and reached
  the model (injected, or returned by the recall tool) during it.
- Stale misuse: probes after a change where a memory stating the outdated fact
  reached the model; "stale still active" counts the old fact not being replaced.
- Cost: agent turn tokens / cost, plus background memory upkeep (extraction calls).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from statistics import mean
from typing import Any

from . import MEMORY_RESULTS_DIR

VARIANT_ORDER = ("none", "inject", "tools", "extract-tools", "full")


@dataclass
class MemoryRun:
    header: dict[str, Any]
    attempts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def suffix(self) -> str:
        o = self.header.get("options", {})
        parts = []
        if o.get("embedding"):
            parts.append("vec")
        if o.get("fusion", "rrf") != "rrf":
            parts.append(str(o["fusion"]))
        if o.get("top_k", 5) != 5:
            parts.append(f"k{o['top_k']}")
        if o.get("profile_k", 5) != 5:
            parts.append(f"profile{o['profile_k']}")
        return f"[{','.join(parts)}]" if parts else ""


def load_memory_run(path: Path) -> MemoryRun:
    run: MemoryRun | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue  # a half-written last line
        if obj.get("type") == "header":
            run = MemoryRun(obj)
        elif obj.get("type") == "attempt" and run is not None:
            run.attempts.append(obj)
    if run is None:
        raise ValueError(f"{path}: no header line")
    return run


def rescore(runs: Sequence[MemoryRun], scenarios_dir: Path | None = None) -> int:
    """Re-apply the current scenario checks to saved runs (after fixing a checker);
    the model is not called again. Returns the number of attempts rescored."""
    from .model import load_scenarios
    from .runner import score_attempt

    by_id = {s.id: s for s in (load_scenarios(scenarios_dir) if scenarios_dir else load_scenarios())}
    n = 0
    for run in runs:
        for a in run.attempts:
            if a["scenario"] in by_id:
                score_attempt(by_id[a["scenario"]], a)
                n += 1
    return n


def resolve(ref: str, results_dir: Path = MEMORY_RESULTS_DIR) -> Path:
    path = Path(ref)
    if path.is_file():
        return path
    candidate = results_dir / f"{ref}.jsonl"
    if candidate.is_file():
        return candidate
    matches = sorted(results_dir.glob(f"{ref}*.jsonl"))
    if len(matches) == 1:
        return matches[0]
    raise FileNotFoundError(f"no unique memory run matches {ref!r} in {results_dir}")


def _ratio(n: float, d: float) -> float | None:
    return n / d if d else None


@dataclass
class VariantMetrics:
    label: str
    attempts: int = 0
    errors: int = 0
    probes: int = 0
    passed: int = 0
    by_category: dict[str, list[int]] = field(default_factory=lambda: defaultdict(lambda: [0, 0]))
    expect_exist: list[bool] = field(default_factory=list)
    expect_state: list[bool] = field(default_factory=list)
    valid_from: list[bool] = field(default_factory=list)
    kind: list[bool] = field(default_factory=list)
    stored: int = 0
    unmatched: int = 0
    forbidden: int = 0
    forbid_attempts: int = 0
    forbid_violations: int = 0
    retrievable: list[bool] = field(default_factory=list)
    delivered: list[bool] = field(default_factory=list)
    stale_hit: list[bool] = field(default_factory=list)
    stale_stored: list[bool] = field(default_factory=list)
    turns: int = 0
    turn_in: list[int] = field(default_factory=list)
    turn_out: list[int] = field(default_factory=list)
    turn_cost: list[float] = field(default_factory=list)
    latency: list[float] = field(default_factory=list)
    context_ms: list[float] = field(default_factory=list)
    context_chars: list[int] = field(default_factory=list)
    upkeep_in: int = 0
    upkeep_out: int = 0
    upkeep_cost: float = 0.0
    measured_steps: list[int] = field(default_factory=list)
    tool_remember: int = 0
    tool_recall: int = 0

    @property
    def qa(self) -> float | None:
        return _ratio(self.passed, self.probes)

    @property
    def precision(self) -> float | None:
        return _ratio(self.stored - self.unmatched - self.forbidden, self.stored)


def aggregate(runs: Sequence[MemoryRun]) -> dict[str, VariantMetrics]:
    out: dict[str, VariantMetrics] = {}
    for run in runs:
        for a in run.attempts:
            label = a["variant"] + run.suffix
            m = out.setdefault(label, VariantMetrics(label))
            m.attempts += 1
            m.errors += bool(a.get("error"))
            checks = a.get("memory_checks")
            if checks:
                for e in checks["expect"]:
                    if e["status"] != "inactive":
                        m.expect_exist.append(e["found"])
                    m.expect_state.append(e["ok"])
                    if e.get("valid_from_ok") is not None:
                        m.valid_from.append(e["valid_from_ok"])
                    if e.get("kind_ok") is not None:
                        m.kind.append(e["kind_ok"])
                m.stored += len(a.get("memories", []))
                m.unmatched += len(checks["unmatched"])
                m.forbidden += len(checks["forbidden"])
                if checks.get("has_forbid"):
                    m.forbid_attempts += 1
                    m.forbid_violations += bool(checks["forbidden"])
            for t in a["turns"]:
                m.turns += 1
                if "input_tokens" in t:
                    m.turn_in.append(t["input_tokens"])
                    m.turn_out.append(t["output_tokens"])
                    m.latency.append(t["latency_ms"])
                    if t.get("cost") is not None:
                        m.turn_cost.append(t["cost"])
                    if t.get("context_items"):
                        m.context_ms.append(t["context_ms"])
                        m.context_chars.append(t["context_chars"])
                    m.tool_remember += "remember" in t.get("tool_calls", [])
                    m.tool_recall += "recall" in t.get("tool_calls", [])
                up = t.get("upkeep") or {}
                m.upkeep_in += up.get("input_tokens", 0)
                m.upkeep_out += up.get("output_tokens", 0)
                m.upkeep_cost += up.get("cost") or 0.0
                p = t.get("probe")
                if p is None:
                    continue
                m.probes += 1
                m.passed += p["passed"]
                cat = m.by_category[a["category"]]
                cat[0] += p["passed"]
                cat[1] += 1
                if "retrievable" in p:
                    m.retrievable.append(p["retrievable"])
                    if p["retrievable"]:
                        m.delivered.append(p["relevant_hit"])
                if "stale_hit" in p:
                    m.stale_hit.append(p["stale_hit"])
                    m.stale_stored.append(p["stale_stored"])
                if p.get("measure_steps") and "steps" in t:
                    m.measured_steps.append(t["steps"])
    return dict(sorted(out.items(), key=lambda kv: _order(kv[0])))


def _order(label: str) -> tuple[int, str]:
    base = label.split("[", 1)[0]
    return (VARIANT_ORDER.index(base) if base in VARIANT_ORDER else 99, label)


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{100 * x:.0f}%"


def _frac(flags: Sequence[bool]) -> str:
    return "-" if not flags else f"{100 * sum(flags) / len(flags):.0f}% ({sum(flags)}/{len(flags)})"


def _avg(values: Sequence[float], fmt: str = "{:.0f}") -> str:
    return "-" if not values else fmt.format(mean(values))


def render(runs: Sequence[MemoryRun], retrieval: dict[str, Any] | None = None, details: str | None = None) -> str:
    metrics = aggregate(runs)
    labels = list(metrics)
    lines = [f"# Memory eval: {', '.join(r.header['run_id'] for r in runs)}", ""]
    h = runs[0].header if runs else {}
    lines.append(f"agent `{h.get('provider')}:{h.get('model')}` (effort {h.get('effort')}), extraction "
                 f"`{h.get('curator_model')}`, {len(h.get('scenarios', []))} scenarios x {h.get('repeat')} attempt(s)")
    lines += ["", "| metric | " + " | ".join(labels) + " |", "|---|" + "---:|" * len(labels)]

    def row(name: str, fn: Any) -> None:
        lines.append(f"| {name} | " + " | ".join(fn(metrics[label]) for label in labels) + " |")

    row("attempts (errors)", lambda m: f"{m.attempts} ({m.errors})")
    row("**QA accuracy**", lambda m: f"**{_pct(m.qa)}** ({m.passed}/{m.probes})")
    row("extraction recall", lambda m: _frac(m.expect_exist))
    row("memory state accuracy", lambda m: _frac(m.expect_state))
    row("precision (lower bound)", lambda m: f"{_pct(m.precision)} ({m.stored} stored)" if m.stored else "-")
    row("forbidden stored (scenarios)", lambda m: f"{m.forbid_violations}/{m.forbid_attempts}"
        if m.forbid_attempts else "-")
    row("valid_from accuracy", lambda m: _frac(m.valid_from))
    row("kind accuracy", lambda m: _frac(m.kind))
    row("relevant memory existed", lambda m: _frac(m.retrievable))
    row("**delivery recall**", lambda m: _frac(m.delivered))
    row("stale misuse (delivered)", lambda m: _frac(m.stale_hit))
    row("stale still active", lambda m: _frac(m.stale_stored))
    row("turns using remember / recall", lambda m: f"{m.tool_remember} / {m.tool_recall}")
    row("avg turn tokens in / out", lambda m: f"{_avg(m.turn_in)} / {_avg(m.turn_out)}")
    row("avg turn latency", lambda m: _avg([x / 1000 for x in m.latency], "{:.1f}s"))
    row("avg recall time / injected chars", lambda m: f"{_avg(m.context_ms, '{:.0f}ms')} / {_avg(m.context_chars)}"
        if m.context_ms else "-")
    row("agent cost / turn", lambda m: _avg(m.turn_cost, "${:.5f}"))
    row("upkeep cost / turn", lambda m: f"${m.upkeep_cost / m.turns:.5f}" if m.turns and m.upkeep_cost else "-")
    row("upkeep tokens in / out", lambda m: f"{m.upkeep_in} / {m.upkeep_out}" if m.upkeep_in else "-")
    row("procedure probe steps", lambda m: _avg(m.measured_steps, "{:.1f}"))

    cats = sorted({c for m in metrics.values() for c in m.by_category})
    lines += ["", "### QA accuracy by category", "", "| category | " + " | ".join(labels) + " |",
              "|---|" + "---:|" * len(labels)]
    for c in cats:
        cells = []
        for label in labels:
            p, n = metrics[label].by_category.get(c, [0, 0])
            cells.append(f"{p}/{n}" if n else "-")
        lines.append(f"| {c} | " + " | ".join(cells) + " |")

    if retrieval:
        lines += ["", render_retrieval(retrieval)]
    if details:
        lines += ["", render_details(runs, details)]
    return "\n".join(lines)


def render_retrieval(result: dict[str, Any]) -> str:
    ks = result["ks"]
    lines = [f"### Retrieval benchmark ({result['memories']} memories, {result['queries']} queries"
             f"{', embedding ' + result['embedding'] if result.get('embedding') else ''})", "",
             "| method | " + " | ".join(f"R@{k}" for k in ks) + " | MRR | " +
             " | ".join(f"R@5 {c}" for c in result["categories"]) + " |",
             "|---|" + "---:|" * (len(ks) + 1 + len(result["categories"]))]
    for name, r in result["methods"].items():
        cells = [_pct(r["recall"][str(k)]) for k in ks] + [f"{r['mrr']:.2f}"]
        cells += [_pct(r["by_category"].get(c)) for c in result["categories"]]
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def render_details(runs: Sequence[MemoryRun], variant: str) -> str:
    lines = [f"### Details: {variant}", "", "Failed probes:", ""]
    for run in runs:
        for a in run.attempts:
            if a["variant"] + run.suffix != variant:
                continue
            for t in a["turns"]:
                p = t.get("probe")
                if p and not p["passed"]:
                    answer = " ".join(t["answer"].split())[:160]
                    lines.append(f"- `{a['scenario']}#{a['attempt']}` {'; '.join(p['problems'])} "
                                 f"(delivered: {p.get('relevant_hit', '-')}) - {answer}")
    lines += ["", "Memories not matching any expected / allowed pattern (precision review):", ""]
    for run in runs:
        for a in run.attempts:
            if a["variant"] + run.suffix != variant or not a.get("memory_checks"):
                continue
            by_id = {m["id"]: m for m in a["memories"]}
            for mid in a["memory_checks"]["unmatched"]:
                m = by_id[mid]
                lines.append(f"- `{a['scenario']}#{a['attempt']}` {m['kind']}/{m['status']}: {m['content']}")
            for mid in a["memory_checks"]["forbidden"]:
                m = by_id[mid]
                lines.append(f"- **forbidden** `{a['scenario']}#{a['attempt']}` {m['kind']}/{m['status']}: "
                             f"{m['content']}")
    return "\n".join(lines)


def main(argv: Iterable[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m evals.memory.report")
    p.add_argument("runs", nargs="+")
    p.add_argument("--retrieval", type=Path, help="JSON written by evals.memory.retrieval --json")
    p.add_argument("--details", help="variant label to list failed probes and unmatched memories for")
    p.add_argument("--results-dir", type=Path, default=MEMORY_RESULTS_DIR)
    p.add_argument("--rescore", action="store_true",
                   help="re-apply the current scenario checks to the saved answers and memories (no model calls)")
    args = p.parse_args(list(argv) if argv is not None else None)
    try:
        runs = [load_memory_run(resolve(r, args.results_dir)) for r in args.runs]
        retrieval = json.loads(args.retrieval.read_text(encoding="utf-8")) if args.retrieval else None
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.rescore:
        print(f"(rescored {rescore(runs)} attempts with the current scenario checks)\n")
    print(render(runs, retrieval, args.details))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
