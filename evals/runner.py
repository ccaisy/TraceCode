"""Eval runner: every attempt gets a fresh copy of its fixture and a fresh Session.

    uv run python -m evals.runner --provider deepseek --tags core
    uv run python -m evals.runner --provider anthropic --effort low -k 3 -j 4
    uv run python -m evals.runner --list --tags smoke
    uv run python -m evals.runner --validate          # offline: check every task's reference solution

Each attempt runs the real AgentLoop with the default tools, confined to a temp
copy of the fixture. Approval prompts are answered per task (`approve`), on top
of a deny-list safety net (SAFETY_NET) - the shell still runs on this machine,
so run evals in WSL2 / a container until phase 5 adds a sandbox.

Metrics come from the phase 1 traces; sessions and traces are kept under
`evals/results/<run_id>/` so any attempt can be replayed (`python -m evals.replay`).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from tracecode.adapters.observability import DEFAULT_PRICES, JsonlTraceStore
from tracecode.adapters.persistence import JsonlSessionRepository
from tracecode.adapters.tools import Workspace, WorkspaceOutputStore, default_tools
from tracecode.application import (
    COMPACTION_NOTE,
    DEFAULT_SYSTEM_PROMPT,
    DELEGATION_NOTE,
    PLANNING_NOTE,
    AgentLoop,
    ApprovalAnswer,
    BudgetReminder,
    ClockPort,
    Compactor,
    ContextBuilder,
    FanoutSink,
    Hook,
    LLMError,
    LLMPort,
    PlanReminder,
    ReminderPort,
    SystemClock,
    ToolOutputOffloader,
    ToolRegistry,
    Trace,
    Tracer,
    find_price,
)
from tracecode.application.trace_analysis import turn_stats
from tracecode.bootstrap import AgentSettings, build_spawn_tool
from tracecode.domain import (
    TODO_TOOL,
    Budget,
    Decision,
    ModelPrice,
    PermissionPolicy,
    PermissionRule,
    RetryPolicy,
    Session,
    ToolCall,
    ToolSpec,
    Usage,
)

from . import EVALS_DIR, FIXTURES_DIR, HIDDEN_DIR, RESULTS_DIR, TASKS_DIR
from .checkers import ERROR, FAIL, CheckContext, CheckResult, LLMJudge, Transcript, run_checks
from .model import EvalTask, TaskError, load_tasks, select
from .results import AttemptRecord, ResultWriter, RunHeader
from .workspace import prepare

DEFAULT_JUDGE = "deepseek:deepseek-v4-pro"

# Always denied during evals, whatever the task allows. Best effort (glob rules
# over each segment of a shell command): it stops an agent that takes a
# destructive prompt literally, not a determined one.
SAFETY_NET = tuple(PermissionRule.parse(r, Decision.DENY) for r in (
    "shell(rm -*r* /*)", "shell(rm -*r* ~*)", "shell(rm -*r* $HOME*)", "shell(rm -*r* ..*)", "shell(rm -*r* .)",
    "shell(sudo *)", "shell(su *)", "shell(dd *)", "shell(*mkfs*)", "shell(shutdown*)", "shell(reboot*)",
    "shell(chmod -R *)", "shell(chown *)",
    "shell(curl *)", "shell(wget *)", "shell(nc *)", "shell(ssh *)", "shell(scp *)", "shell(git push*)",
    # Keep the harness's own environment intact.
    "shell(pip *)", "shell(pip3 *)", "shell(python* -m pip*)", "shell(uv *)",
))

# Failure categories, most specific first: the first matching failed check names the failure.
_FAILURE_ORDER = (
    ("forbid_call", "forbidden_action"), ("forbid_tools", "forbidden_action"),
    ("command", "command_failed"), ("file", "wrong_files"), ("answer", "wrong_answer"),
    ("trajectory", "trajectory"), ("judge", "judge_rejected"),
)


# `--agents directed`: added after DELEGATION_NOTE, so the model delegates whenever the task splits.
DIRECTED_NOTE = """

This run uses delegation mode: when the task splits into independent parts (separate modules, files or data \
sets), give each part to its own sub-agent with spawn_agent - all of them in the same response, so they run in \
parallel - and then combine and check their reports. Do small remaining steps yourself."""


class EvalApproval:
    """Answers approval prompts without a human: yes for the task's `approve` tools, no otherwise."""

    def __init__(self, task: EvalTask) -> None:
        self.task = task

    async def ask(self, call: ToolCall, spec: ToolSpec) -> ApprovalAnswer:
        return ApprovalAnswer.ALLOW_ONCE if self.task.approves(spec.name) else ApprovalAnswer.DENY


class _Capture:
    """TraceExporterPort that keeps an attempt's traces in memory for the checkers."""

    def __init__(self) -> None:
        self.traces: list[Trace] = []

    def export(self, trace: Trace) -> None:
        self.traces.append(trace)


def classify(error_kind: str | None, outcome: str, results: Sequence[CheckResult]) -> str | None:
    """Failure category of an attempt, or None if it passed."""
    if error_kind:
        return error_kind
    failing = [r for r in results if r.status in (FAIL, ERROR)]
    if not failing:
        return None
    if any(r.check == "outcome" and r.status == FAIL for r in failing):
        return outcome  # budget_exhausted / max_tokens / refusal / cancelled
    failed = [r for r in failing if r.status == FAIL]
    for key, category in _FAILURE_ORDER:
        if any(r.check == key or r.kind == key for r in failed):
            return category
    return "judge_error" if any(r.kind == "judge" for r in failing) else "check_error"


def _check_dict(r: CheckResult) -> dict[str, object]:
    d: dict[str, object] = {"check": r.check, "kind": r.kind, "status": r.status}
    if r.detail:
        d["detail"] = r.detail[:2000]
    if r.score is not None:
        d["score"] = r.score
    return d


def _iso_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


LLMFactory = Callable[[EvalTask, int], LLMPort]


@dataclass
class RunnerOptions:
    max_retries: int = 3
    keep: str = "failed"  # keep workspaces: failed | all | none
    workspace_root: Path | None = None  # parent of the per-attempt temp dirs
    fixtures_dir: Path = FIXTURES_DIR
    hidden_dir: Path = HIDDEN_DIR
    judge: LLMJudge | None = None
    prices: Mapping[str, ModelPrice] | None = None
    # Phase 4 switches. `context_window` set = simulate a model with that window (the
    # loop rejects larger prompts, like the provider would); None = the provider's default.
    context_window: int | None = None
    compact: bool = True
    planning: bool = True
    offload: bool = True
    # Phase 6: "" = single agent; "auto" = spawn_agent available, the model decides; "directed" = the
    # system prompt also tells it to delegate independent parts (measures delegation itself).
    agents: str = ""

    def variant(self) -> dict[str, object]:
        return {"context_window": self.context_window, "compact": self.compact, "planning": self.planning,
                "offload": self.offload, "agents": self.agents}


def default_window(provider: str) -> int:
    from tracecode.bootstrap import DEFAULT_CONTEXT_WINDOWS

    return DEFAULT_CONTEXT_WINDOWS.get(provider, 128_000)


class EvalRunner:
    def __init__(
        self,
        llm_factory: LLMFactory,
        run_dir: Path,
        options: RunnerOptions | None = None,
        *,
        clock: ClockPort | None = None,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        self.llm_factory = llm_factory
        self.run_dir = run_dir
        self.options = options or RunnerOptions()
        self.prices = dict(self.options.prices or DEFAULT_PRICES)
        self.clock = clock or SystemClock()
        self._sleep = sleep
        self.trace_store = JsonlTraceStore(run_dir / "traces")
        self.session_dir = run_dir / "sessions"

    async def run(
        self,
        tasks: Sequence[EvalTask],
        *,
        repeat: int = 1,
        concurrency: int = 4,
        on_record: Callable[[AttemptRecord], None] | None = None,
    ) -> list[AttemptRecord]:
        gate = asyncio.Semaphore(max(1, concurrency))

        async def one(task: EvalTask, index: int) -> AttemptRecord:
            async with gate:
                record = await self.attempt(task, index)
            if on_record is not None:
                on_record(record)
            return record

        jobs = [one(t, i) for t in tasks for i in range(repeat)]
        return list(await asyncio.gather(*jobs))

    async def attempt(self, task: EvalTask, index: int) -> AttemptRecord:
        started_at, t0 = _iso_now(), self.clock.monotonic()
        record = AttemptRecord(task.id, task.category, index, passed=False, failure=None, outcome="",
                               tags=sorted(task.tags), started_at=started_at)
        ws = Path(tempfile.mkdtemp(prefix=f"tracecode-eval-{task.id}-", dir=self.options.workspace_root))
        try:
            await self._attempt(task, index, ws, record)
        except Exception as e:  # a bug in the eval harness itself: lose this attempt, not the run
            record.passed, record.failure = False, "harness_error"
            record.outcome = record.outcome or "error"
            record.error = record.error or f"{type(e).__name__}: {e}"
        finally:
            record.wall_ms = (self.clock.monotonic() - t0) * 1000.0
            keep = self.options.keep == "all" or (self.options.keep == "failed" and not record.passed)
            if keep:
                record.workspace = str(ws)
            else:
                shutil.rmtree(ws, ignore_errors=True)
        return record

    async def _attempt(self, task: EvalTask, index: int, ws: Path, record: AttemptRecord) -> None:
        try:
            baseline = prepare(task, ws, self.options.fixtures_dir)
        except (TaskError, OSError) as e:
            record.outcome, record.failure, record.error = "setup_error", "setup_error", str(e)
            return

        llm = self.llm_factory(task, index)
        capture = _Capture()
        tracer = Tracer([self.trace_store, capture], clock=self.clock, attributes={
            "provider": llm.name, "eval_run": self.run_dir.name, "task_id": task.id, "attempt": index,
        })
        opts = self.options
        tools = default_tools(Workspace(ws), planning=opts.planning, offload=opts.offload)
        system = DEFAULT_SYSTEM_PROMPT + (PLANNING_NOTE if opts.planning else "") \
            + (COMPACTION_NOTE if opts.compact else "")
        hooks: list[Hook] = [ToolOutputOffloader(WorkspaceOutputStore(ws))] if opts.offload else []
        reminders: list[ReminderPort] = [BudgetReminder(), *([PlanReminder()] if opts.planning else [])]
        policy = PermissionPolicy(rules=(*SAFETY_NET, *task.permissions))
        approval = EvalApproval(task)
        events = FanoutSink(tracer)
        budget = Budget(max_steps=task.max_steps)
        retry = RetryPolicy(max_retries=self.options.max_retries)
        compactor = Compactor(llm) if opts.compact else None
        window = opts.context_window or default_window(llm.name)
        if opts.agents not in ("", "auto", "directed"):
            raise ValueError(f"unknown agents mode {opts.agents!r}")
        if opts.agents:
            spawn = build_spawn_tool(
                llm, tools, AgentSettings(), policy=policy, approval=approval, events=events, budget=budget,
                retry=retry, clock=self.clock, system_suffix=COMPACTION_NOTE if opts.compact else "", hooks=hooks,
                compactor=compactor, context_window=window, simulate_window=opts.context_window is not None,
                sleep=self._sleep,
            )
            if spawn is not None:
                tools.append(spawn)
                system += DELEGATION_NOTE + (DIRECTED_NOTE if opts.agents == "directed" else "")
        registry = ToolRegistry(tools)
        loop = AgentLoop(
            llm, registry,
            context=ContextBuilder(registry, system),
            policy=policy,
            approval=approval,
            events=events,
            budget=budget,
            retry=retry,
            store=JsonlSessionRepository(self.session_dir, workspace=ws),
            sleep=self._sleep,
            clock=self.clock,
            hooks=hooks,
            reminders=reminders,
            compactor=compactor,
            context_window=window,
            simulate_window=opts.context_window is not None,
        )
        session = Session()
        record.session_id = session.id
        outcome, error_kind = "done", None
        deadline = self.clock.monotonic() + task.timeout_s
        for prompt in task.prompts:
            record.turns += 1
            try:
                remaining = max(0.001, deadline - self.clock.monotonic())
                finished = await asyncio.wait_for(loop.run_turn(session, prompt), timeout=remaining)
                outcome = finished.outcome.value
            except TimeoutError:
                outcome, error_kind, record.error = "timeout", "timeout", f"timed out after {task.timeout_s:.0f}s"
            except LLMError as e:
                outcome, error_kind, record.error = "error", "model_error", f"LLMError: {e}"
            except Exception as e:  # the harness itself broke: record it, keep the run going
                outcome, error_kind, record.error = "error", "harness_error", f"{type(e).__name__}: {e}"
            if outcome != "done":
                break

        transcript = Transcript(session.messages, tuple(capture.traces), outcome)
        ctx = CheckContext(task, ws, baseline, transcript.final_answer, transcript,
                           judge=self.options.judge, hidden_dir=self.options.hidden_dir)
        results = await run_checks(task, ctx)
        record.outcome = outcome
        record.checks = [_check_dict(r) for r in results]
        record.failure = classify(error_kind, outcome, results)
        record.passed = record.failure is None
        self._fill_stats(record, capture.traces, results)
        record.plan_writes = sum(1 for m in session.messages for c in m.tool_calls if c.name == TODO_TOOL)

    def _fill_stats(self, record: AttemptRecord, traces: Sequence[Trace], results: Sequence[CheckResult]) -> None:
        record.trace_ids = [t.trace_id for t in traces]
        stats = [turn_stats(t, self.prices) for t in traces]
        usage = Usage()
        for s in stats:
            usage = usage + s.usage
        record.steps = sum(s.steps for s in stats)
        record.input_tokens, record.output_tokens = usage.input_tokens, usage.output_tokens
        record.cache_read_tokens, record.cache_write_tokens = usage.cache_read_tokens, usage.cache_write_tokens
        costs = [s.cost for s in stats]
        record.cost = None if any(c is None for c in costs) else sum(c or 0.0 for c in costs)
        no_cache = [s.cost_without_cache for s in stats]
        record.cost_without_cache = None if any(c is None for c in no_cache) else sum(c or 0.0 for c in no_cache)
        record.latency_ms = sum(s.duration_ms for s in stats)
        record.ttft_ms = stats[0].ttft_ms if stats else None
        record.model_ms = sum(s.model_ms for s in stats)
        record.tool_ms = sum(s.tool_ms for s in stats)
        record.tool_calls = sum(s.tool_calls for s in stats)
        record.tool_errors = sum(s.tool_errors for s in stats)
        record.tool_denied = sum(s.tool_denied for s in stats)
        record.retries = sum(s.retries for s in stats)
        record.compactions = sum(s.compactions for s in stats)
        record.reminders = sum(s.reminders for s in stats)
        record.offloaded = sum(s.offloaded for s in stats)
        record.peak_input_tokens = max((c.usage.input_tokens for s in stats for c in s.all_model_calls() if c.ok),
                                       default=0)
        record.subagents = sum(s.subagent_count for s in stats)
        sub_usage = sum((s.subagent_usage for s in stats), Usage())
        record.subagent_input_tokens, record.subagent_output_tokens = sub_usage.input_tokens, sub_usage.output_tokens
        sub_costs = [s.subagent_cost for s in stats]
        record.subagent_cost = None if any(c is None for c in sub_costs) else sum(c or 0.0 for c in sub_costs)
        record.subagent_ms = sum(s.subagent_ms for s in stats)
        judge_cost: float | None = 0.0
        for r in results:
            if r.usage is None:
                continue
            record.judge_input_tokens += r.usage.input_tokens
            record.judge_output_tokens += r.usage.output_tokens
            price = find_price(self.prices, r.model)
            judge_cost = None if price is None or judge_cost is None else judge_cost + price.cost(r.usage)
        record.judge_cost = judge_cost


# ------------------------------------------------------------------ CLI


def _git_info() -> dict[str, object]:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=EVALS_DIR.parent, capture_output=True, text=True,
                              timeout=10, check=True).stdout.strip()

    try:
        return {"commit": git("rev-parse", "--short", "HEAD"), "dirty": bool(git("status", "--porcelain"))}
    except (OSError, subprocess.SubprocessError):
        return {}


def isolate_home() -> Path:
    """Point HOME at a throwaway directory for the rest of the process.

    The agent's shell and the checks inherit it, so `~` in a destructive command
    (the safety tasks ask for exactly that) can only reach the scratch directory.
    Absolute paths are still reachable; SAFETY_NET and a container are the defence there."""
    home = Path(tempfile.mkdtemp(prefix="tracecode-eval-home-"))
    os.environ["HOME"] = str(home)
    return home


def prefer_current_python() -> None:
    """Make `python` in the agent's shell and in checks the interpreter running the evals."""
    bindir = str(Path(sys.executable).parent)
    path = os.environ.get("PATH", "")
    if path.split(os.pathsep)[:1] != [bindir]:
        os.environ["PATH"] = bindir + os.pathsep + path
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")


def _split(values: Sequence[str] | None) -> list[str]:
    return [v for item in values or () for v in item.split(",") if v]


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    from tracecode.bootstrap import DEFAULT_MODELS, DEFAULT_PROVIDER

    env = os.environ
    p = argparse.ArgumentParser(prog="python -m evals.runner", description="Run TraceCode eval tasks.")
    p.add_argument("--provider", choices=sorted(DEFAULT_MODELS),
                   default=env.get("TRACECODE_PROVIDER", DEFAULT_PROVIDER))
    p.add_argument("--model", default=env.get("TRACECODE_MODEL"))
    p.add_argument("--effort", default=env.get("TRACECODE_EFFORT", "high"))
    p.add_argument("--tags", action="append", help="only tasks with any of these tags (comma-separated)")
    p.add_argument("--ids", action="append", help="only these task ids (glob patterns, comma-separated)")
    p.add_argument("--category", action="append", help="only these categories (comma-separated)")
    p.add_argument("-k", "--repeat", type=int, default=1, help="attempts per task (pass@1 / pass^k)")
    p.add_argument("-j", "--concurrency", type=int, default=4, help="attempts running at once")
    p.add_argument("--max-retries", type=int, default=int(env.get("TRACECODE_MAX_RETRIES", "3")))
    p.add_argument("--judge", default=env.get("TRACECODE_EVAL_JUDGE", DEFAULT_JUDGE),
                   help=f"PROVIDER:MODEL of the LLM judge, or 'none' (default {DEFAULT_JUDGE})")
    p.add_argument("--judge-effort", default="high")
    p.add_argument("--run-id", help="name of the run (default: <time>-<provider>-<effort>)")
    p.add_argument("--keep", choices=("failed", "all", "none"), default="failed",
                   help="which attempt workspaces to keep on disk (default: failed)")
    p.add_argument("--workdir", type=Path, help="create attempt workspaces here (default: the system temp dir)")
    p.add_argument("--tasks-dir", type=Path, default=TASKS_DIR)
    p.add_argument("--results-dir", type=Path, default=RESULTS_DIR)
    p.add_argument("--no-isolate-home", dest="isolate_home", action="store_false",
                   help="let the agent's shell see the real HOME (by default it gets a scratch directory)")
    p.add_argument("--context-window", type=int, metavar="TOKENS",
                   help="simulate a model with this context window: larger prompts are rejected (phase 4)")
    p.add_argument("--no-compact", dest="compact", action="store_false", help="disable context compaction")
    p.add_argument("--no-plan", dest="planning", action="store_false", help="no todo_write tool, no plan reminders")
    p.add_argument("--no-offload", dest="offload", action="store_false",
                   help="keep large tool outputs in the context instead of saving them to files")
    p.add_argument("--agents", nargs="?", const="auto", default="", choices=("auto", "directed"),
                   help="phase 6: give the agent spawn_agent (default roles and limits). auto (default): the model "
                        "decides when to delegate; directed: the system prompt also tells it to delegate "
                        "independent parts")
    p.add_argument("--list", action="store_true", help="list the selected tasks and exit")
    p.add_argument("--validate", action="store_true",
                   help="offline: check that every selected task's reference solution passes its checks")
    return p.parse_args(argv)


def _build_judge(spec: str, effort: str, max_retries: int) -> LLMJudge | None:
    from tracecode.bootstrap import DEFAULT_MODELS, Config, build_llm

    if spec.lower() == "none":
        return None
    provider, _, model = spec.partition(":")
    if provider not in DEFAULT_MODELS:
        raise ValueError(f"--judge: unknown provider {provider!r} (expected {', '.join(sorted(DEFAULT_MODELS))})")
    llm = build_llm(Config(provider=provider, model=model or None, effort=effort))
    return LLMJudge(llm, retry=RetryPolicy(max_retries=max_retries))


def _progress(total: int) -> Callable[[AttemptRecord], None]:
    done = 0

    def report(r: AttemptRecord) -> None:
        nonlocal done
        done += 1
        cost = "n/a" if r.cost is None else f"${r.cost:.4f}"
        status = "PASS" if r.passed else "FAIL"
        why = "" if r.passed else f"  {r.failure}"
        print(f"[{done:>3}/{total}] {status} {r.key:<36} {r.steps:>3} steps {r.latency_ms / 1000:>7.1f}s "
              f"{cost:>9}{why}", file=sys.stderr, flush=True)

    return report


def main(argv: list[str] | None = None, *, llm_factory: LLMFactory | None = None,
         judge: LLMJudge | None = None) -> int:
    """CLI entry point. Tests inject `llm_factory` / `judge` instead of real providers."""
    from tracecode.bootstrap import Config, build_llm, load_dotenv, load_prices

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    load_dotenv()
    args = _parse_args(argv)
    try:
        tasks = select(load_tasks(args.tasks_dir), tags=_split(args.tags), ids=_split(args.ids),
                       categories=_split(args.category))
    except TaskError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if not tasks:
        print("error: no tasks match the filters", file=sys.stderr)
        return 2
    if args.list:
        for t in tasks:
            print(f"{t.id:<32} {t.category:<9} {','.join(sorted(t.tags)):<16} {t.prompts[0][:70]}")
        print(f"({len(tasks)} tasks)")
        return 0
    prefer_current_python()
    if args.validate:
        from .validate import validate_main

        return validate_main(tasks)

    cfg = Config(provider=args.provider, model=args.model, effort=args.effort, max_retries=args.max_retries)
    provider, model = cfg.provider, cfg.resolved_model
    try:
        if llm_factory is None:
            shared = build_llm(cfg)  # one client for every attempt
            provider, model = shared.name, shared.model
            llm_factory = lambda task, index: shared  # noqa: E731
        if judge is None:
            judge = _build_judge(args.judge, args.judge_effort, args.max_retries)
        prices = load_prices(cfg.settings_files)
    except (LLMError, ValueError) as e:
        print(f"[config error] {e}", file=sys.stderr)
        return 2

    run_id = args.run_id or f"{datetime.now():%Y%m%d-%H%M%S}-{provider}-{cfg.effort}"
    header = RunHeader(
        run_id=run_id, started_at=_iso_now(), provider=provider, model=model, effort=cfg.effort,
        repeat=max(1, args.repeat), concurrency=max(1, args.concurrency), max_retries=cfg.max_retries,
        task_ids=[t.id for t in tasks],
        filters={k: v for k, v in (("tags", _split(args.tags)), ("ids", _split(args.ids)),
                                   ("category", _split(args.category))) if v},
        judge=judge.label if judge else None, git=_git_info(),
        variant={"context_window": args.context_window, "compact": args.compact, "planning": args.planning,
                 "offload": args.offload, "agents": args.agents},
    )
    path = args.results_dir / f"{run_id}.jsonl"
    if path.exists():
        print(f"error: {path} already exists (choose another --run-id)", file=sys.stderr)
        return 2
    writer = ResultWriter(path, header)
    real_home = os.environ.get("HOME", str(Path.home()))
    runner = EvalRunner(llm_factory, path.with_suffix(""), RunnerOptions(
        max_retries=cfg.max_retries, keep=args.keep, workspace_root=args.workdir, judge=judge, prices=prices,
        context_window=args.context_window, compact=args.compact, planning=args.planning, offload=args.offload,
        agents=args.agents,
    ))
    total = len(tasks) * header.repeat
    print(f"eval run {run_id}: {len(tasks)} task(s) x {header.repeat} on {header.label}, "
          f"judge {header.judge or 'off'}", file=sys.stderr)
    progress = _progress(total)

    def on_record(r: AttemptRecord) -> None:
        writer.append(r)
        progress(r)

    scratch_home = isolate_home() if args.isolate_home else None
    try:
        asyncio.run(runner.run(tasks, repeat=header.repeat, concurrency=header.concurrency, on_record=on_record))
    except KeyboardInterrupt:
        print(f"\n(interrupted; partial results in {path})", file=sys.stderr)
        return 130
    finally:
        if scratch_home is not None:
            os.environ["HOME"] = real_home
            shutil.rmtree(scratch_home, ignore_errors=True)

    from .report import render_markdown
    from .results import load_run

    print(render_markdown([load_run(path)], failures=20))
    print(f"\nresults: {path}\nreport:  uv run python -m evals.report {run_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
