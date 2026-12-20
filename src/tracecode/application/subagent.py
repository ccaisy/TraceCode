"""Sub-agents (phase 6): run a delegated task in a fresh session and hand back a report.

`SubagentRunner.run` is what the `spawn_agent` tool calls. For each sub-agent it builds
a new `AgentLoop` from the parent's own parts:

- a fresh `Session` holding only the task text (the parent's history is not shared);
- a `ToolRegistry` cut down by the role (`domain.delegation.child_tools`), plus a
  `spawn_agent` of its own only while the depth limit allows;
- `PermissionPolicy.narrowed(...)`: the parent's rules and nothing more;
- approvals go to the parent's approval port through one lock for the whole tree,
  so parallel sub-agents never interleave prompts;
- a `Budget` carved out of the parent turn's (`child_budget`); the sub-agent's usage
  comes back in `ToolOutput.usage` and the loop charges it to the parent turn;
- events go to the parent's sink wrapped in `SubagentEvent`, so the console shows
  progress and the parent `Tracer` nests the sub-agent's spans under the
  spawn_agent tool call (one trace for the whole tree).

Only the final report goes back to the parent model: tool outputs and reasoning of
the sub-agent stay in its own session.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Awaitable, Callable, Mapping, Sequence

from ..domain import (
    DEFAULT_ROLES,
    AgentRole,
    Budget,
    DelegationError,
    DelegationLimits,
    DomainEvent,
    PermissionPolicy,
    RetryPolicy,
    Session,
    SubagentEvent,
    ToolCall,
    ToolOutput,
    ToolSpec,
    TurnFinished,
    TurnOutcome,
    Usage,
    child_budget,
    child_tools,
)
from .agent_loop import AgentLoop
from .compactor import Compactor
from .context import ContextBuilder
from .hooks import Hook
from .ports import ApprovalAnswer, ApprovalPort, ClockPort, EventSinkPort, LLMError, LLMPort, ToolContext, ToolPort
from .registry import ToolRegistry
from .reminders import ReminderPort

SUBAGENT_SYSTEM_PROMPT = """\
You are a TraceCode sub-agent. The main agent delegated one task to you. You cannot ask \
it or the user anything: work with what the task says, and make reasonable assumptions \
when it leaves something open (state them in your report). Work efficiently: start \
from the files and paths the task names, put independent tool calls in one response, \
and stop once the task is done - do not check more than the task asks for. End with a \
final message that is your report. It is the only thing the main agent will see (not \
your tool calls or their outputs), so make it self-contained and specific: findings \
with file paths and line numbers, what you changed, what you verified, and what is \
still open. Keep it concise. Do not work on anything outside the task."""

# Revised after the phase 6 evals (docs/reports/multi_agent.md): delegate before reading
# the files yourself, say what read-only roles cannot do, spot-check instead of redoing.
DELEGATION_NOTE = """

Delegation: spawn_agent hands a self-contained subtask to a sub-agent that starts with \
a fresh context and returns only its final report. It pays off for independent pieces \
of work that each need many steps or a lot of output - separate modules to \
investigate, separate files to write or fix. Delegate them early, before reading their \
files yourself, and put all the spawn_agent calls in one response so they run in \
parallel. A sub-agent knows only the task text: keep it short but complete (goal, \
paths, constraints, what to report). Do quick lookups, small tasks and tightly coupled \
edits yourself - every sub-agent starts from zero. Read-only roles cannot run \
commands. Rely on the reports for routine facts and spot-check only what is critical; \
do not redo the sub-agents' work."""


class _ChildSink:
    """Wraps every event of one sub-agent's turn for the parent's sink and remembers how it ended."""

    def __init__(self, parent: EventSinkPort, call_id: str, agent_id: str, role: str, depth: int) -> None:
        self.parent = parent
        self.call_id, self.agent_id, self.role, self.depth = call_id, agent_id, role, depth
        self.finished: TurnFinished | None = None

    def publish(self, event: DomainEvent) -> None:
        if isinstance(event, TurnFinished):
            self.finished = event
        self.parent.publish(SubagentEvent(self.call_id, self.agent_id, self.role, self.depth, event))


class SerialApproval:
    """One approval prompt at a time for a whole tree of agents."""

    def __init__(self, inner: ApprovalPort, lock: asyncio.Lock) -> None:
        self.inner, self.lock = inner, lock

    async def ask(self, call: ToolCall, spec: ToolSpec) -> ApprovalAnswer:
        async with self.lock:
            return await self.inner.ask(call, spec)


def _report(session: Session) -> str:
    """The sub-agent's last assistant text (its report)."""
    for message in reversed(session.messages):
        if message.role == "assistant" and message.text.strip():
            return message.text.strip()
    return ""


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


class SubagentRunner:
    """Starts sub-agents for one agent (the main agent, or a sub-agent at `depth`).

    `tools` are the parent's tools, without its own spawn_agent; `make_tool` builds the
    spawn_agent tool around a runner (the tool lives in the adapters), used to give a
    sub-agent its own while `limits.max_depth` allows. `hooks` / `reminders` are what
    sub-agents run with (bootstrap passes the offloader and the audit log, not the
    memory curator)."""

    def __init__(
        self,
        llm: LLMPort,
        tools: Sequence[ToolPort],
        *,
        policy: PermissionPolicy,
        approval: ApprovalPort,
        events: EventSinkPort,
        budget: Budget | None = None,
        roles: Mapping[str, AgentRole] = DEFAULT_ROLES,
        limits: DelegationLimits | None = None,
        system_suffix: str = "",
        hooks: Sequence[Hook] = (),
        reminders: Sequence[ReminderPort] = (),
        compactor: Compactor | None = None,
        context_window: int | None = None,
        simulate_window: bool = False,
        retry: RetryPolicy | None = None,
        clock: ClockPort | None = None,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
        make_tool: Callable[[SubagentRunner], ToolPort] | None = None,
        depth: int = 0,
        _lock: asyncio.Lock | None = None,
        _ids: itertools.count[int] | None = None,
    ) -> None:
        if not roles:
            raise ValueError("at least one sub-agent role is needed")
        self.llm = llm
        self.tools = tuple(tools)
        self.policy = policy
        self.approval = approval
        self.events = events
        self.budget = budget or Budget()
        self.roles = dict(roles)
        self.limits = limits or DelegationLimits()
        self.system_suffix = system_suffix
        self.hooks = tuple(hooks)
        self.reminders = tuple(reminders)
        self.compactor = compactor
        self.context_window = context_window
        self.simulate_window = simulate_window
        self.retry = retry or RetryPolicy()
        self.clock = clock
        self._sleep = sleep
        self.make_tool = make_tool
        self.depth = depth
        self._lock = _lock or asyncio.Lock()
        self._ids = _ids or itertools.count(1)
        self._slots: asyncio.Semaphore | None = None

    @property
    def can_delegate(self) -> bool:
        return self.depth < self.limits.max_depth

    def system_prompt(self, role: AgentRole) -> str:
        return f"{SUBAGENT_SYSTEM_PROMPT}\n\n{role.prompt}{self.system_suffix}"

    async def run(
        self, task: str, role_name: str, ctx: ToolContext, *, tools: Sequence[str] | None = None,
        max_steps: int | None = None,
    ) -> ToolOutput:
        role = self.roles.get(role_name)
        if role is None:
            return ToolOutput.error(f"Unknown role '{role_name}'. Roles: {', '.join(sorted(self.roles))}")
        if not task.strip():
            return ToolOutput.error("The task is empty: describe what the sub-agent should do and report.")
        try:
            names = child_tools(role, {t.spec.name: t.spec.effect for t in self.tools}, tools)
            budget = child_budget(self.budget, ctx.turn_usage, role, self.limits, max_steps, ctx.parallel)
        except DelegationError as e:
            return ToolOutput.error(f"Sub-agent not started: {e}")
        if self._slots is None:
            self._slots = asyncio.Semaphore(self.limits.max_concurrent)
        async with self._slots:
            return await self._run(task, role, names, budget, ctx)

    async def _run(self, task: str, role: AgentRole, names: frozenset[str], budget: Budget,
                   ctx: ToolContext) -> ToolOutput:
        agent_id = f"{role.name}-{next(self._ids)}"
        depth = self.depth + 1
        sink = _ChildSink(self.events, ctx.call_id, agent_id, role.name, depth)
        tools: list[ToolPort] = [t for t in self.tools if t.spec.name in names]
        child: SubagentRunner | None = None
        if self.make_tool is not None and depth < self.limits.max_depth:
            # Its own sub-agents get at most its tools (an explorer cannot start a worker that writes).
            child = SubagentRunner(
                self.llm, tools, policy=self.policy, approval=self.approval, events=sink, budget=budget,
                roles=self.roles, limits=self.limits, system_suffix=self.system_suffix, hooks=self.hooks,
                reminders=self.reminders, compactor=self.compactor, context_window=self.context_window,
                simulate_window=self.simulate_window, retry=self.retry, clock=self.clock, sleep=self._sleep,
                make_tool=self.make_tool, depth=depth, _lock=self._lock, _ids=self._ids,
            )
            tools.append(self.make_tool(child))
        policy = self.policy.narrowed(frozenset(t.spec.name for t in tools))
        if child is not None:
            child.policy = policy
        registry = ToolRegistry(tools)
        loop = AgentLoop(
            self.llm, registry,
            context=ContextBuilder(registry, self.system_prompt(role)),
            policy=policy,
            approval=SerialApproval(self.approval, self._lock),
            events=sink,
            budget=budget,
            retry=self.retry,
            sleep=self._sleep,
            clock=self.clock,
            hooks=self.hooks,
            reminders=self.reminders,
            compactor=self.compactor,
            context_window=self.context_window,
            simulate_window=self.simulate_window,
        )
        session = Session()
        error = ""
        try:
            await loop.run_turn(session, task)
        except LLMError as e:  # the sub-agent's model failed for good; the parent can retry or go on
            error = f"model error: {e}"
        except Exception as e:  # never let a sub-agent crash the parent's turn
            error = f"{type(e).__name__}: {e}"
        finished = sink.finished
        usage = finished.usage if finished is not None else Usage()
        outcome = finished.outcome if finished is not None else TurnOutcome.ERROR
        steps = finished.steps if finished is not None else 0
        report = _report(session)
        head = (f"[sub-agent {agent_id}: {outcome.value}, {steps} step(s), "
                f"{_k(usage.input_tokens)} input / {_k(usage.output_tokens)} output tokens]")
        if error or outcome in (TurnOutcome.ERROR, TurnOutcome.REFUSAL, TurnOutcome.CONTEXT_OVERFLOW):
            detail = error or (finished.detail if finished else "") or outcome.value
            body = f"\nThe sub-agent failed ({detail})."
            if report:
                body += f" Its last message:\n{report}"
            return ToolOutput(head + body, is_error=True, usage=usage)
        if outcome is not TurnOutcome.DONE:
            why = {
                TurnOutcome.BUDGET_EXHAUSTED: f"it ran out of budget ({budget.max_steps} steps)",
                TurnOutcome.MAX_TOKENS: "its reply hit the output-token limit",
            }.get(outcome, outcome.value)
            report = (f"(stopped early: {why}; the report may be incomplete)\n" + (report or "(no report)"))
        return ToolOutput(f"{head}\n{report or '(the sub-agent ended without a report)'}", usage=usage)
