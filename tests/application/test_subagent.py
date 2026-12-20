"""Sub-agents (phase 6): spawn_agent through a real AgentLoop, with a fake model routed by task."""

import asyncio

import pytest

from tracecode.adapters.llm.fake_llm import PROVIDER, Fail, ManualClock, call_tools, reply
from tracecode.adapters.tools import SpawnAgentTool
from tracecode.application import (
    SUBAGENT,
    AgentLoop,
    ApprovalAnswer,
    FanoutSink,
    LLMError,
    ModelCompleted,
    SubagentRunner,
    ToolRegistry,
    Tracer,
    build_timeline,
    summarize,
)
from tracecode.domain import (
    DEFAULT_ROLES,
    SPAWN_TOOL,
    AgentRole,
    Budget,
    Decision,
    DelegationLimits,
    Effect,
    ModelPrice,
    PermissionPolicy,
    PermissionRule,
    Session,
    SubagentEvent,
    TextDelta,
    ToolCallDenied,
    ToolOutput,
    ToolSpec,
    TurnFinished,
    TurnOutcome,
    Usage,
)

SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}


class Echo:
    def __init__(self, name="look", effect=Effect.READ_ONLY):
        self.spec = ToolSpec(name, name, SCHEMA, effect, permission_key="x")
        self.calls = []

    async def run(self, input, ctx):
        self.calls.append(input["x"])
        return ToolOutput(f"{self.spec.name}:{input['x']}")


class RoutedLLM:
    """Each agent gets its own script, chosen by a key found in its first user message
    (the main prompt or the sub-agent's task). Tracks how many calls are in flight."""

    name = PROVIDER
    model = "fake-model"

    def __init__(self, routes, delay=0.0):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.requests = {k: [] for k in routes}
        self.delay = delay
        self.active = self.peak = 0

    def key(self, request):
        first = request.messages[0].text
        return next(k for k in self.routes if k in first)

    async def stream(self, request):
        key = self.key(request)
        self.requests[key].append(request)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        step = self.routes[key].pop(0)
        if isinstance(step, Fail):
            raise step.error
        response = step(request) if callable(step) else step
        if response.message.text:
            yield TextDelta(response.message.text)
        yield ModelCompleted(response)


class Sink:
    def __init__(self):
        self.events = []

    def publish(self, e):
        self.events.append(e)


class Approver:
    def __init__(self, answer=ApprovalAnswer.ALLOW_ONCE, wait=0.0):
        self.answer, self.wait, self.asked = answer, wait, []
        self.active = self.peak = 0

    async def ask(self, call, spec):
        self.asked.append(call.name)
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(self.wait)
        self.active -= 1
        return self.answer


def build(routes, *tools, approval=None, limits=None, budget=None, roles=DEFAULT_ROLES, events=None, delay=0.0,
          policy=None, clock=None):
    llm = RoutedLLM(routes, delay)
    events = events or Sink()
    policy = policy or PermissionPolicy()
    approval = approval or Approver()
    budget = budget or Budget()
    runner = SubagentRunner(llm, tools, policy=policy, approval=approval, events=events, budget=budget,
                            roles=roles, limits=limits, make_tool=SpawnAgentTool, clock=clock)
    registry = ToolRegistry([*tools, SpawnAgentTool(runner)])
    loop = AgentLoop(llm, registry, policy=policy, approval=approval, events=events, budget=budget, clock=clock)
    return loop, llm, events, runner


def spawn(task, role="explorer", **extra):
    return (SPAWN_TOOL, {"task": task, "role": role, **extra})


def tool_result(session, index=-2):
    """The (single) tool result of the main session's message `index`."""
    return session.messages[index].blocks[0]


async def test_spawn_runs_a_fresh_subagent_and_returns_only_its_report():
    look = Echo("look")
    loop, llm, sink, _ = build({
        "MAIN": [call_tools(spawn("TASK-A: find the parser")), reply("summary")],
        "TASK-A": [call_tools(("look", {"x": "parser"}), text="looking"), reply("parser is in p.py:3")],
    }, look, Echo("write", Effect.WRITES))
    session = Session()
    result = await loop.run_turn(session, "MAIN prompt")

    assert result.outcome is TurnOutcome.DONE and look.calls == ["parser"]
    out = tool_result(session)
    assert not out.is_error and out.content.endswith("parser is in p.py:3")
    assert out.content.startswith("[sub-agent explorer-1: done, 2 step(s)") and "look:parser" not in out.content
    child_first = llm.requests["TASK-A"][0]
    assert [m.text for m in child_first.messages] == ["TASK-A: find the parser"]  # fresh context, task only
    assert {t.name for t in child_first.tools} == {"look"}  # explorer: read-only, no nested spawn at depth 1
    assert "sub-agent" in child_first.system and "Role: explorer" in child_first.system
    # the sub-agent's usage (2 calls x Usage(10, 5)) is charged to the main turn
    assert result.usage == Usage(40, 20)
    assert len(session.messages) == 4  # prompt, spawn call, report, answer: no sub-agent messages


async def test_parallel_spawns_run_concurrently_and_results_keep_call_order():
    loop, llm, _, _ = build({
        "MAIN": [call_tools(spawn("TASK-A"), spawn("TASK-B"), spawn("TASK-C")), reply("done")],
        "TASK-A": [reply("report A")], "TASK-B": [reply("report B")], "TASK-C": [reply("report C")],
    }, Echo(), delay=0.01)
    session = Session()
    await loop.run_turn(session, "MAIN")
    assert llm.peak == 3
    results = session.messages[-2].blocks
    assert [r.content.splitlines()[-1] for r in results] == ["report A", "report B", "report C"]


async def test_max_concurrent_caps_running_subagents():
    loop, llm, _, _ = build({
        "MAIN": [call_tools(spawn("TASK-A"), spawn("TASK-B"), spawn("TASK-C")), reply("done")],
        "TASK-A": [reply("a")], "TASK-B": [reply("b")], "TASK-C": [reply("c")],
    }, Echo(), limits=DelegationLimits(max_concurrent=2), delay=0.01)
    await loop.run_turn(Session(), "MAIN")
    assert llm.peak == 2


async def test_depth_limit_and_tools_never_exceed_the_parent():
    write = Echo("write", Effect.WRITES)
    loop, llm, _, _ = build({
        "MAIN": [call_tools(spawn("TASK-E: explore", "explorer")), reply("ok")],
        "TASK-E": [call_tools(spawn("TASK-W: nested worker", "worker")), reply("explored")],
        "TASK-W": [call_tools(("write", {"x": "f"})), reply("nested done")],
    }, Echo("look"), write, limits=DelegationLimits(max_depth=2))
    session = Session()
    await loop.run_turn(session, "MAIN")
    assert {t.name for t in llm.requests["TASK-E"][0].tools} == {"look", SPAWN_TOOL}
    # a worker started by an explorer only gets the explorer's tools, and no spawn at max depth
    assert {t.name for t in llm.requests["TASK-W"][0].tools} == {"look"}
    assert write.calls == []
    nested = llm.requests["TASK-E"][1].messages[-1].blocks[0]
    assert nested.content.startswith("[sub-agent worker-2: done") and "Unknown tool 'write'" not in nested.content
    assert "explored" in tool_result(session).content


async def test_requested_tools_outside_the_role_are_an_error_result():
    loop, _, _, _ = build({"MAIN": [call_tools(spawn("TASK-A", "explorer", tools=["write"])), reply("ok")]},
                          Echo("look"), Echo("write", Effect.WRITES))
    session = Session()
    await loop.run_turn(session, "MAIN")
    out = tool_result(session)
    assert out.is_error and "not available to the explorer role" in out.content


async def test_unknown_role_is_rejected_by_the_schema():
    loop, _, sink, _ = build({"MAIN": [call_tools(spawn("TASK-A", "boss")), reply("ok")]}, Echo())
    session = Session()
    await loop.run_turn(session, "MAIN")
    assert tool_result(session).is_error and "not in" in tool_result(session).content


async def test_subagent_approvals_go_to_the_parent_port_one_at_a_time():
    write = Echo("write", Effect.WRITES)
    approval = Approver(wait=0.01)
    loop, _, _, _ = build({
        "MAIN": [call_tools(spawn("TASK-A", "worker"), spawn("TASK-B", "worker")), reply("ok")],
        "TASK-A": [call_tools(("write", {"x": "a"})), reply("wrote a")],
        "TASK-B": [call_tools(("write", {"x": "b"})), reply("wrote b")],
    }, write, approval=approval)
    await loop.run_turn(Session(), "MAIN")
    assert approval.asked == ["write", "write"] and approval.peak == 1
    assert sorted(write.calls) == ["a", "b"]


async def test_parent_rules_bind_the_subagent():
    write = Echo("write", Effect.WRITES)
    policy = PermissionPolicy(rules=(PermissionRule.parse("write(secret*)", Decision.DENY),))
    loop, _, sink, _ = build({
        "MAIN": [call_tools(spawn("TASK-A", "worker")), reply("ok")],
        "TASK-A": [call_tools(("write", {"x": "secret.txt"})), reply("could not write")],
    }, write, policy=policy)
    await loop.run_turn(Session(), "MAIN")
    assert write.calls == []
    denied = [e.event for e in sink.events if isinstance(e, SubagentEvent) and isinstance(e.event, ToolCallDenied)]
    assert denied and denied[0].by == "rule"


async def test_a_deny_rule_on_the_role_blocks_the_spawn():
    policy = PermissionPolicy(rules=(PermissionRule.parse("spawn_agent(worker)", Decision.DENY),))
    loop, llm, _, _ = build({"MAIN": [call_tools(spawn("TASK-A", "worker")), reply("ok")], "TASK-A": []},
                            Echo(), policy=policy)
    session = Session()
    await loop.run_turn(session, "MAIN")
    assert tool_result(session).is_error and llm.requests["TASK-A"] == []


async def test_step_budget_stops_the_subagent_and_says_so():
    loop, _, _, _ = build({
        "MAIN": [call_tools(spawn("TASK-A", max_steps=1)), reply("ok")],
        "TASK-A": [call_tools(("look", {"x": "1"}), text="partial notes")],
    }, Echo())
    session = Session()
    await loop.run_turn(session, "MAIN")
    out = tool_result(session).content
    assert "budget_exhausted" in out and "stopped early" in out and "partial notes" in out


async def test_parallel_subagents_share_the_parents_token_budget():
    seen = []

    def report(request):
        return reply("r")

    loop, _, _, runner = build({
        "MAIN": [call_tools(spawn("TASK-A"), spawn("TASK-B")), reply("ok")],
        "TASK-A": [report], "TASK-B": [report],
    }, Echo(), budget=Budget(max_output_tokens=105))
    original = runner._run

    async def spy(task, role, names, budget, ctx):
        seen.append(budget.max_output_tokens)
        return await original(task, role, names, budget, ctx)

    runner._run = spy
    await loop.run_turn(Session(), "MAIN")
    assert seen == [50, 50]  # (105 - 5 spent by the main agent) // 2


async def test_a_failing_subagent_is_an_error_result_not_a_crash():
    loop, _, _, _ = build({
        "MAIN": [call_tools(spawn("TASK-A")), reply("I will do it myself")],
        "TASK-A": [Fail(LLMError("bad request"))],
    }, Echo())
    session = Session()
    result = await loop.run_turn(session, "MAIN")
    out = tool_result(session)
    assert result.outcome is TurnOutcome.DONE
    assert out.is_error and "failed" in out.content and "bad request" in out.content


async def test_cancelling_the_parent_cancels_its_subagents():
    class Hang:
        spec = ToolSpec("hang", "hang", SCHEMA, Effect.READ_ONLY)

        async def run(self, input, ctx):
            await asyncio.Event().wait()

    sink = Sink()
    loop, _, _, _ = build({
        "MAIN": [call_tools(spawn("TASK-A"))],
        "TASK-A": [call_tools(("hang", {"x": "1"}))],
    }, Hang(), events=sink)
    session = Session()
    task = asyncio.create_task(loop.run_turn(session, "MAIN"))
    for _ in range(50):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ends = [e for e in sink.events if isinstance(e, TurnFinished)]
    child_ends = [e.event for e in sink.events if isinstance(e, SubagentEvent) and isinstance(e.event, TurnFinished)]
    assert [e.outcome for e in ends] == [TurnOutcome.CANCELLED]
    assert [e.outcome for e in child_ends] == [TurnOutcome.CANCELLED]
    assert session.pending_tool_calls() == ()


async def test_custom_roles_appear_in_the_tool_schema():
    tester = AgentRole("tester", "runs tests", "Role: tester.", tools=frozenset({"look"}))
    loop, _, _, _ = build({"MAIN": [reply("ok")]}, Echo(), roles={"tester": tester})
    spec = loop.registry.get(SPAWN_TOOL).spec
    assert spec.input_schema["properties"]["role"]["enum"] == ["tester"]
    assert "- tester: runs tests" in spec.description


# ------------------------------------------------------------------ tracing


async def test_one_trace_holds_the_whole_tree():
    clock = ManualClock()
    exported = []
    tracer = Tracer([type("E", (), {"export": lambda self, t: exported.append(t)})()], clock=clock)
    loop, _, _, _ = build({
        "MAIN": [call_tools(spawn("TASK-E: explore", "explorer"), spawn("TASK-B: other", "explorer")), reply("ok")],
        "TASK-E": [call_tools(spawn("TASK-G: deeper", "explorer")), reply("explored")],
        "TASK-G": [call_tools(("look", {"x": "1"})), reply("deep")],
        "TASK-B": [reply("b")],
    }, Echo("look"), events=FanoutSink(tracer), limits=DelegationLimits(max_depth=2), clock=clock)
    session = Session()
    await loop.run_turn(session, "MAIN")

    assert len(exported) == 1  # sub-agent turns are part of the main turn's trace
    trace = exported[0]
    assert {s.trace_id for s in trace.spans} == {trace.trace_id}
    by_id = {s.span_id: s for s in trace.spans}
    subs = trace.descendants(SUBAGENT)
    assert sorted(s.attributes["agent_id"] for s in subs) == ["explorer-1", "explorer-2", "explorer-3"]
    for sub in subs:
        parent = by_id[sub.parent_span_id]
        assert parent.name == "tool_call" and parent.attributes["tool"] == SPAWN_TOOL
        assert parent.attributes["call_id"] == sub.attributes["call_id"]
    deep = next(s for s in subs if s.attributes["depth"] == 2)
    assert by_id[by_id[deep.parent_span_id].parent_span_id].attributes["agent_id"] == "explorer-1"

    # the main agent's own spans exclude the sub-agents'
    assert [s.attributes["step"] for s in trace.children("model_call")] == [1, 2]
    assert [s.attributes["agent_id"] for s in trace.subagents()] == ["explorer-1", "explorer-2"]
    explorer = trace.subtree(trace.subagents()[0])
    assert [s.attributes["tool"] for s in explorer.children("tool_call")] == [SPAWN_TOOL]
    assert len(explorer.descendants("model_call")) == 4

    stats = summarize([trace], {"fake-model": ModelPrice(1_000_000, 1_000_000, 1_000_000, 1_000_000)}).turns[0]
    assert len(stats.model_calls) == 2 and len(stats.all_model_calls()) == 7
    assert stats.subagent_count == 3 and [s.subagent_count for s in stats.subagents] == [1, 0]
    assert stats.usage == Usage(70, 35)  # every call charged to the main turn
    assert stats.cost == pytest.approx(105.0)  # main + sub-agents (all priced)
    assert stats.subagent_usage == Usage(50, 25)

    timeline = build_timeline(trace, session.messages)
    lines = [e for e in timeline if e.kind == SUBAGENT]
    assert [e.title for e in lines] == ["subagent explorer-1 (explorer) -> done",
                                        "subagent explorer-2 (explorer) -> done"]
    assert "task: TASK-E: explore" in lines[0].details
    assert any(d.startswith("its sub-agents: explorer-3") for d in lines[0].details)


async def test_jsonl_store_round_trips_the_tree(tmp_path):
    from tracecode.adapters.observability import JsonlTraceStore

    store = JsonlTraceStore(tmp_path)
    loop, _, _, _ = build({
        "MAIN": [call_tools(spawn("TASK-A")), reply("ok")],
        "TASK-A": [reply("a")],
    }, Echo(), events=Tracer([store]))
    session = Session()
    await loop.run_turn(session, "MAIN")
    [trace] = store.load(session.id)
    assert [s.attributes["agent_id"] for s in trace.subagents()] == ["explorer-1"]
    assert summarize([trace], {}).turns[0].subagent_count == 1
