"""Memory eval runner: every (scenario, variant, attempt) gets a fresh memory store,
workspace and simulated clock, then plays the scenario's sessions in order.

    uv run python -m evals.memory.runner --variants none,full -k 2 -j 6
    uv run python -m evals.memory.runner --validate        # offline: load scenarios, check fixtures

Variants (how memory is written / how it reaches the model):

    none           no memory at all
    inject         automatic extraction + automatic <memory> injection, no memory tools
    tools          memory tools only (the model decides to remember / recall; phase 3a)
    extract-tools  automatic extraction, read only through the recall tool
    full           extraction + injection + tools (the default configuration)

Time: session `day: N` sets the simulated wall clock to 2026-10-01 09:00 UTC + N days
(plus real elapsed time), so relative dates, supersede intervals and TTLs behave as
if the sessions were days apart. Latencies use the real monotonic clock.

Determinism: the background curator is drained after every turn, so the next turn
always sees the memories of the previous one (in real use the next message usually
arrives after the ~2 s update anyway).
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tracecode.adapters.memory import SqliteMemoryStore
from tracecode.adapters.observability import DEFAULT_PRICES, JsonlTraceStore
from tracecode.adapters.persistence import JsonlSessionRepository
from tracecode.adapters.tools import Workspace, default_tools, memory_tools
from tracecode.application import (
    DEFAULT_SYSTEM_PROMPT,
    AgentLoop,
    ApprovalAnswer,
    ContextBuilder,
    EmbeddingPort,
    LLMError,
    LLMPort,
    MemoryConfig,
    MemoryContextProvider,
    MemoryCurator,
    MemoryService,
    ToolRegistry,
    Trace,
    Tracer,
    memory_system_note,
)
from tracecode.application.trace_analysis import split_traces, turn_stats, upkeep_stats
from tracecode.bootstrap import MEMORY_ALLOW_RULES
from tracecode.domain import (
    Budget,
    MemoryItem,
    MemoryStatus,
    Message,
    ModelPrice,
    PermissionPolicy,
    RetryPolicy,
    Session,
    ToolCall,
    ToolCallBlock,
    ToolResultBlock,
    ToolSpec,
)

from ..runner import SAFETY_NET, _git_info, isolate_home, prefer_current_python
from . import MEMORY_FIXTURES_DIR, MEMORY_RESULTS_DIR, SCENARIOS_DIR
from .model import Probe, Scenario, ScenarioError, any_group, group_hit, load_scenarios, select

BASE_TIME = datetime(2026, 10, 1, 9, 0, tzinfo=UTC).timestamp()
_DAY = 86_400.0
_MARK = re.compile(r"\[mem:([0-9a-z]{4,32})\]")


@dataclass(frozen=True)
class Variant:
    name: str
    memory: bool
    extract: bool = False
    inject: bool = False
    tools: bool = False


VARIANTS = {
    "none": Variant("none", memory=False),
    "inject": Variant("inject", memory=True, extract=True, inject=True),
    "tools": Variant("tools", memory=True, tools=True),
    "extract-tools": Variant("extract-tools", memory=True, extract=True, tools=True),
    "full": Variant("full", memory=True, extract=True, inject=True, tools=True),
}


class SimClock:
    """Wall time = base + simulated day offset + real elapsed time; monotonic is real."""

    def __init__(self, base: float = BASE_TIME) -> None:
        self.base = base
        self.offset = 0.0
        self._m0 = time.monotonic()

    def monotonic(self) -> float:
        return time.monotonic()

    def wall(self) -> float:
        return self.base + self.offset + (time.monotonic() - self._m0)

    def set_day(self, day: float) -> None:
        self.offset = day * _DAY
        self._m0 = time.monotonic()


class _Approval:
    def __init__(self, approve: frozenset[str]) -> None:
        self.approve = approve

    async def ask(self, call: ToolCall, spec: ToolSpec) -> ApprovalAnswer:
        return ApprovalAnswer.ALLOW_ONCE if spec.name in self.approve else ApprovalAnswer.DENY


class _Capture:
    def __init__(self) -> None:
        self.traces: list[Trace] = []

    def export(self, trace: Trace) -> None:
        self.traces.append(trace)


@dataclass
class Options:
    top_k: int = 5
    profile_k: int = 5
    fusion: str = "rrf"
    embedder: EmbeddingPort | None = None
    max_retries: int = 3
    turn_timeout_s: float = 300.0
    keep_workspaces: bool = False


def _date(t: float | None) -> str | None:
    return None if t is None else datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d")


def memory_dict(m: MemoryItem) -> dict[str, Any]:
    return {
        "id": m.id, "kind": m.kind.value, "status": m.status.value, "content": m.content,
        "scope": m.scope.value, "provenance": m.provenance.value, "created": _date(m.created_at),
        "valid_from": _date(m.valid_from), "valid_to": _date(m.valid_to), "superseded_by": m.superseded_by,
        "importance": m.importance,
    }


def _answer(messages: Sequence[Message]) -> str:
    for m in reversed(messages):
        if m.role == "assistant" and m.text.strip():
            return m.text.strip()
    return ""


def delivered_ids(turn_traces: Sequence[Trace], messages: Sequence[Message]) -> tuple[list[str], list[str]]:
    """(ids injected in <memory> blocks, ids returned by recall tool calls) during one turn."""
    injected = [str(i) for t in turn_traces for s in t.children("context") for i in s.attributes.get("item_ids", [])]
    recall_calls = {b.id for m in messages for b in m.blocks if isinstance(b, ToolCallBlock) and b.name == "recall"}
    recalled = [mid for m in messages for b in m.blocks
                if isinstance(b, ToolResultBlock) and b.call_id in recall_calls and not b.is_error
                for mid in _MARK.findall(b.content)]
    return injected, recalled


def evaluate_probe(probe: Probe, answer: str, delivered: Sequence[str], known: dict[str, MemoryItem],
                   before: Sequence[MemoryItem], has_memory: bool) -> dict[str, Any]:
    problems = probe.answer_problems(answer)
    out: dict[str, Any] = {"passed": not problems, "problems": problems}
    seen = [known[i] for i in dict.fromkeys(delivered) if i in known]
    if probe.relevant and has_memory:
        out["retrievable"] = any(m.status is MemoryStatus.ACTIVE and any_group(m.content, probe.relevant)
                                 for m in before)
        out["relevant_hit"] = any(any_group(m.content, probe.relevant) for m in seen)
    if probe.stale and has_memory:
        out["stale_stored"] = any(m.status is MemoryStatus.ACTIVE and any_group(m.content, probe.stale)
                                  for m in before)
        out["stale_hit"] = any(any_group(m.content, probe.stale) for m in seen)
    return out


def evaluate_memories(scenario: Scenario, final: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Checks on the final store, given as `memory_dict` rows (so saved results can be rescored)."""
    expects = []
    for e in scenario.expect:
        matching = [m for m in final if group_hit(m["content"], e.match)]
        if e.status == "inactive":
            ok = not any(m["status"] == "active" for m in matching)
        else:
            ok = any(m["status"] == e.status for m in matching)
        row: dict[str, Any] = {"match": list(e.match), "status": e.status, "found": bool(matching), "ok": ok,
                               "ids": [m["id"] for m in matching]}
        if e.kind is not None:
            row["kind_ok"] = any(m["kind"] == e.kind for m in matching) if matching else None
        if e.valid_from is not None:
            cands = [m for m in matching if m["status"] == "active"] or matching
            row["valid_from_ok"] = any((m["valid_from"] or "").startswith(e.valid_from) for m in cands) \
                if cands else None
            row["valid_from_got"] = [m["valid_from"] for m in cands]
        expects.append(row)
    forbidden = [m["id"] for m in final if any_group(m["content"], scenario.forbid)]
    groups = [e.match for e in scenario.expect] + list(scenario.allow)
    unmatched = [m["id"] for m in final if not any_group(m["content"], groups) and m["id"] not in forbidden]
    return {"expect": expects, "forbidden": forbidden, "unmatched": unmatched, "has_forbid": bool(scenario.forbid)}


def score_attempt(scenario: Scenario, record: dict[str, Any]) -> None:
    """(Re)compute every content-based check of a finished attempt from its saved turns
    and final memories: answers, which delivered memories were relevant / stale, whether
    a stale fact is still active at the end, and the final-store checks. Only
    `retrievable` (needs the store as it was before the turn) is kept as recorded."""
    probes = {(si, ti): t.probe for si, s in enumerate(scenario.sessions) for ti, t in enumerate(s.turns)
              if t.probe is not None}
    memories = record.get("memories") or []
    by_id = {m["id"]: m for m in memories}
    for row in record["turns"]:
        probe = probes.get((row["session"], row["turn"]))
        if probe is None or "probe" not in row:
            continue
        p = row["probe"]
        p["problems"] = probe.answer_problems(row["answer"])
        p["passed"] = not p["problems"]
        delivered = [by_id[i]["content"] for i in dict.fromkeys([*row["injected"], *row["recalled"]]) if i in by_id]
        if "relevant_hit" in p:
            p["relevant_hit"] = any(any_group(c, probe.relevant) for c in delivered)
        if "stale_hit" in p:
            p["stale_hit"] = any(any_group(c, probe.stale) for c in delivered)
            p["stale_stored"] = any(m["status"] == "active" and any_group(m["content"], probe.stale)
                                    for m in memories)
    if record.get("memory_checks") is not None:
        record["memory_checks"] = evaluate_memories(scenario, memories)


class MemoryEvalRunner:
    def __init__(self, agent_llm: LLMPort, curator_llm: LLMPort, run_dir: Path, options: Options | None = None,
                 prices: dict[str, ModelPrice] | None = None, fixtures_dir: Path = MEMORY_FIXTURES_DIR) -> None:
        self.agent_llm = agent_llm
        self.curator_llm = curator_llm
        self.run_dir = run_dir
        self.options = options or Options()
        self.prices = prices or dict(DEFAULT_PRICES)
        self.fixtures_dir = fixtures_dir
        self.trace_store = JsonlTraceStore(run_dir / "traces")
        self.session_dir = run_dir / "sessions"

    async def run(self, jobs: Sequence[tuple[Scenario, Variant, int]], concurrency: int = 4,
                  on_record: Any = None) -> list[dict[str, Any]]:
        gate = asyncio.Semaphore(max(1, concurrency))

        async def one(job: tuple[Scenario, Variant, int]) -> dict[str, Any]:
            async with gate:
                record = await self.attempt(*job)
            if on_record is not None:
                on_record(record)
            return record

        return list(await asyncio.gather(*(one(j) for j in jobs)))

    async def attempt(self, scenario: Scenario, variant: Variant, index: int) -> dict[str, Any]:
        root = Path(tempfile.mkdtemp(prefix=f"tracecode-memeval-{scenario.id}-{variant.name}-"))
        record: dict[str, Any] = {
            "type": "attempt", "scenario": scenario.id, "category": scenario.category, "variant": variant.name,
            "attempt": index, "turns": [], "error": None,
        }
        t0 = time.monotonic()
        store: SqliteMemoryStore | None = None
        try:
            store = await self._attempt(scenario, variant, index, root, record)
        except Exception as e:  # harness bug: lose this attempt, not the run
            record["error"] = f"harness_error: {type(e).__name__}: {e}"
        finally:
            if store is not None:
                store.close()
            record["wall_ms"] = (time.monotonic() - t0) * 1000.0
            if self.options.keep_workspaces:
                record["workdir"] = str(root)
            else:
                shutil.rmtree(root, ignore_errors=True)
        return record

    async def _attempt(self, scenario: Scenario, variant: Variant, index: int, root: Path,
                       record: dict[str, Any]) -> SqliteMemoryStore | None:
        ws = root / "ws"
        if scenario.fixture:
            shutil.copytree(self.fixtures_dir / scenario.fixture, ws)
        else:
            ws.mkdir()
        clock = SimClock()
        capture = _Capture()
        tracer = Tracer([self.trace_store, capture], clock=clock, attributes={
            "eval_run": self.run_dir.name, "scenario": scenario.id, "variant": variant.name, "attempt": index,
        })
        opts = self.options
        memory: MemoryService | None = None
        store: SqliteMemoryStore | None = None
        curator: MemoryCurator | None = None
        if variant.memory:
            emb = opts.embedder
            store = SqliteMemoryStore(root / "memory.db", embedding_model=emb.name if emb else None)
            counter = itertools.count(1)
            memory = MemoryService(
                store, user_id="eval-user", workspace_id=f"ws-{scenario.id}", clock=clock, embedder=emb,
                config=MemoryConfig(inject=variant.inject, top_k=opts.top_k, fusion=opts.fusion,
                                    profile_k=opts.profile_k),
                new_id=lambda: f"m{next(counter):03d}{os.urandom(3).hex()}",
            )
            if variant.extract:
                curator = MemoryCurator(memory, self.curator_llm, tracer=tracer)
        tools = default_tools(Workspace(ws))
        if memory is not None and variant.tools:
            tools += memory_tools(memory)
        registry = ToolRegistry(tools)
        system = DEFAULT_SYSTEM_PROMPT
        if memory is not None:
            system += memory_system_note(curator is not None, tools=variant.tools, inject=variant.inject)
        rules = (*SAFETY_NET, *(MEMORY_ALLOW_RULES if variant.tools else ()))
        loop = AgentLoop(
            self.agent_llm, registry,
            context=ContextBuilder(registry, system),
            policy=PermissionPolicy(rules=rules),
            approval=_Approval(scenario.approve),
            events=tracer,
            budget=Budget(max_steps=scenario.max_steps),
            retry=RetryPolicy(max_retries=opts.max_retries),
            store=JsonlSessionRepository(self.session_dir, workspace=ws),
            clock=clock,
            context_providers=[MemoryContextProvider(memory)] if memory is not None and variant.inject else [],
            hooks=[curator] if curator is not None else [],
        )
        known: dict[str, MemoryItem] = {}
        stop = False
        for si, spec in enumerate(scenario.sessions):
            if stop:
                break
            clock.set_day(spec.day)
            session = Session()
            for ti, turn in enumerate(spec.turns):
                before = await memory.list(include_inactive=True) if memory is not None else []
                known.update({m.id: m for m in before})
                start, n_traces = len(session), len(capture.traces)
                row: dict[str, Any] = {"session": si, "turn": ti, "day": spec.day, "session_id": session.id,
                                       "prompt": turn.say}
                try:
                    finished = await asyncio.wait_for(loop.run_turn(session, turn.say), opts.turn_timeout_s)
                    row["outcome"] = finished.outcome.value
                except TimeoutError:
                    row["outcome"], record["error"] = "timeout", f"turn timed out after {opts.turn_timeout_s:.0f}s"
                    stop = True
                except LLMError as e:
                    row["outcome"], record["error"] = "error", f"model_error: {e}"
                    stop = True
                await loop.drain()
                if memory is not None:
                    known.update({m.id: m for m in await memory.list(include_inactive=True)})
                turns, upkeep = split_traces(capture.traces[n_traces:])
                messages = session.messages[start:]
                row["answer"] = _answer(messages)
                if turns:
                    st = turn_stats(turns[-1], self.prices)
                    row.update(steps=st.steps, input_tokens=st.usage.input_tokens,
                               output_tokens=st.usage.output_tokens, cache_read_tokens=st.usage.cache_read_tokens,
                               cost=st.cost, latency_ms=st.duration_ms, context_ms=st.context_ms,
                               context_items=st.context_items, context_chars=st.context_chars,
                               tool_calls=sorted({b.name for m in messages for b in m.blocks
                                                  if isinstance(b, ToolCallBlock)}))
                ups = [upkeep_stats(u, self.prices) for u in upkeep]
                row["upkeep"] = {
                    "input_tokens": sum(u.usage.input_tokens for u in ups),
                    "output_tokens": sum(u.usage.output_tokens for u in ups),
                    "cost": None if any(u.cost is None for u in ups) else sum(u.cost or 0.0 for u in ups),
                    "ms": sum(u.duration_ms for u in ups),
                    "candidates": sum(u.candidates for u in ups), "dropped": sum(u.dropped for u in ups),
                    "add": sum(u.added for u in ups), "update": sum(u.updated for u in ups),
                    "delete": sum(u.deleted for u in ups), "noop": sum(u.noop for u in ups),
                    "errors": sum(u.status == "error" for u in ups),
                }
                injected, recalled = delivered_ids(turns, messages)
                row["injected"], row["recalled"] = injected, recalled
                if turn.probe is not None:
                    row["probe"] = evaluate_probe(turn.probe, row["answer"], [*injected, *recalled], known, before,
                                                  memory is not None)
                    row["probe"]["measure_steps"] = turn.probe.measure_steps
                record["turns"].append(row)
                if stop:
                    break
        final = await memory.list(include_inactive=True) if memory is not None else []
        record["memories"] = [memory_dict(m) for m in final]
        record["memory_checks"] = {} if memory is not None else None
        score_attempt(scenario, record)
        return store


# ------------------------------------------------------------------ CLI


def _parse(argv: list[str] | None) -> argparse.Namespace:
    from tracecode.bootstrap import DEFAULT_MODELS

    env = os.environ
    p = argparse.ArgumentParser(prog="python -m evals.memory.runner", description="Run the memory eval.")
    p.add_argument("--provider", choices=sorted(DEFAULT_MODELS), default=env.get("TRACECODE_PROVIDER", "deepseek"))
    p.add_argument("--model", default=env.get("TRACECODE_MODEL"))
    p.add_argument("--effort", default="high")
    p.add_argument("--memory-model", default=env.get("TRACECODE_MEMORY_MODEL"))
    p.add_argument("--variants", default="none,inject,tools,extract-tools,full")
    p.add_argument("--ids", action="append")
    p.add_argument("--category", action="append")
    p.add_argument("-k", "--repeat", type=int, default=1)
    p.add_argument("-j", "--concurrency", type=int, default=4)
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--fusion", choices=("rrf", "linear"), default="rrf")
    p.add_argument("--profile-k", type=int, default=5, help="standing preferences / procedures injected (0 = off)")
    p.add_argument("--embedding", choices=("none", "local"), default="none",
                   help="local = fastembed (set HF_ENDPOINT=https://hf-mirror.com if huggingface.co is blocked)")
    p.add_argument("--run-id")
    p.add_argument("--results-dir", type=Path, default=MEMORY_RESULTS_DIR)
    p.add_argument("--scenarios-dir", type=Path, default=SCENARIOS_DIR)
    p.add_argument("--keep", action="store_true", help="keep attempt workspaces and memory databases")
    p.add_argument("--list", action="store_true")
    p.add_argument("--validate", action="store_true", help="offline: load scenarios and check fixtures")
    return p.parse_args(argv)


def _split(values: Sequence[str] | None) -> list[str]:
    return [v for item in values or () for v in item.split(",") if v]


def main(argv: list[str] | None = None, *, agent_llm: LLMPort | None = None,
         curator_llm: LLMPort | None = None) -> int:
    from tracecode.bootstrap import DEFAULT_MEMORY_MODELS, Config, build_llm, load_dotenv, load_prices

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    load_dotenv()
    args = _parse(argv)
    try:
        scenarios = select(load_scenarios(args.scenarios_dir), _split(args.ids), _split(args.category))
    except ScenarioError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    variants = _split([args.variants])
    unknown = [v for v in variants if v not in VARIANTS]
    if unknown or not scenarios:
        print(f"error: unknown variants {unknown}" if unknown else "error: no scenarios match", file=sys.stderr)
        return 2
    if args.list or args.validate:
        for s in scenarios:
            turns = sum(len(x.turns) for x in s.sessions)
            print(f"{s.id:<28} {s.category:<11} {len(s.sessions)} session(s) {turns} turn(s) "
                  f"{len(s.probes)} probe(s) {len(s.expect)} expect {len(s.forbid)} forbid")
        print(f"({len(scenarios)} scenarios, {sum(len(s.probes) for s in scenarios)} probes: valid)")
        return 0

    cfg = Config(provider=args.provider, model=args.model, effort=args.effort)
    try:
        agent_llm = agent_llm or build_llm(cfg)
        memory_model = args.memory_model or DEFAULT_MEMORY_MODELS[cfg.provider]
        curator_llm = curator_llm or build_llm(Config(provider=args.provider, model=memory_model, effort="low"))
        embedder = None
        if args.embedding == "local":
            from tracecode.adapters.embedding.local import FastEmbedEmbedding

            embedder = FastEmbedEmbedding(cache_dir=cfg.home / "models")
    except (LLMError, ValueError, RuntimeError) as e:
        print(f"[config error] {e}", file=sys.stderr)
        return 2
    run_id = args.run_id or f"{datetime.now():%Y%m%d-%H%M%S}-memory-{agent_llm.name}"
    path = args.results_dir / f"{run_id}.jsonl"
    if path.exists():
        print(f"error: {path} already exists", file=sys.stderr)
        return 2
    path.parent.mkdir(parents=True, exist_ok=True)
    header = {
        "type": "header", "run_id": run_id, "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "provider": agent_llm.name, "model": agent_llm.model, "effort": args.effort,
        "curator_model": curator_llm.model, "variants": variants, "repeat": args.repeat,
        "options": {"top_k": args.top_k, "profile_k": args.profile_k, "fusion": args.fusion,
                    "embedding": embedder.name if embedder else None},
        "scenarios": [s.id for s in scenarios], "git": _git_info(),
    }
    path.write_text(json.dumps(header, ensure_ascii=False) + "\n", encoding="utf-8")
    runner = MemoryEvalRunner(agent_llm, curator_llm, path.with_suffix(""),
                              Options(top_k=args.top_k, profile_k=args.profile_k, fusion=args.fusion, embedder=embedder,
                                      keep_workspaces=args.keep),
                              prices=load_prices(cfg.settings_files))
    jobs = [(s, VARIANTS[v], i) for s in scenarios for v in variants for i in range(max(1, args.repeat))]
    done = itertools.count(1)

    def on_record(r: dict[str, Any]) -> None:
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        probes = [t["probe"] for t in r["turns"] if "probe" in t]
        passed = sum(p["passed"] for p in probes)
        print(f"[{next(done):>3}/{len(jobs)}] {r['variant']:<13} {r['scenario']:<26} probes {passed}/{len(probes)}"
              f"  {r['wall_ms'] / 1000:5.1f}s{'  ' + r['error'] if r['error'] else ''}", file=sys.stderr, flush=True)

    print(f"memory eval {run_id}: {len(scenarios)} scenario(s) x {len(variants)} variant(s) x {args.repeat}",
          file=sys.stderr)
    prefer_current_python()
    real_home = os.environ.get("HOME", str(Path.home()))
    scratch = isolate_home()
    try:
        asyncio.run(runner.run(jobs, concurrency=args.concurrency, on_record=on_record))
    except KeyboardInterrupt:
        print(f"\n(interrupted; partial results in {path})", file=sys.stderr)
        return 130
    finally:
        os.environ["HOME"] = real_home
        shutil.rmtree(scratch, ignore_errors=True)

    from .report import load_memory_run, render

    print(render([load_memory_run(path)]))
    print(f"\nresults: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
