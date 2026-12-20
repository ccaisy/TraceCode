"""Phase 6 adapters: spawn_agent rendering in the console, SSE frames, OTel nesting, settings."""

import io
import json

import pytest

from tracecode.adapters.cli.console import ConsoleEventSink
from tracecode.adapters.http.sse import EventStream, subagent_frame
from tracecode.adapters.llm.fake_llm import FakeLLM, ManualClock, call_tools, reply
from tracecode.application import SUBAGENT, AgentLoop, FanoutSink, ToolRegistry, Tracer
from tracecode.bootstrap import Config, build_agent, load_agent_settings, load_config
from tracecode.domain import (
    ApprovalRequested,
    DelegationLimits,
    Effect,
    Session,
    SubagentEvent,
    TextDelta,
    ToolCall,
    ToolCallStarted,
    TurnFinished,
    TurnOutcome,
    TurnStarted,
    Usage,
)


def wrap(event, agent="explorer-1", depth=1):
    return SubagentEvent("c1", agent, agent.split("-")[0], depth, event)


def test_console_shows_subagent_milestones_but_not_its_text():
    out = io.StringIO()
    sink = ConsoleEventSink(out)
    sink.publish(wrap(TurnStarted("s", 0)))
    sink.publish(wrap(TextDelta("secret thoughts")))
    sink.publish(wrap(ToolCallStarted(ToolCall("t1", "grep", {"pattern": "x"}))))
    sink.publish(SubagentEvent("c1", "worker-1", "worker", 1, wrap(ApprovalRequested(ToolCall("t2", "shell", {})),
                                                                      "explorer-2", 2)))
    sink.publish(wrap(TurnFinished(TurnOutcome.DONE, 3, Usage(100, 20), latency_ms=1500)))
    text = out.getvalue()
    assert "secret thoughts" not in text
    assert "[explorer-1] started" in text and '[explorer-1] > grep({"pattern": "x"})' in text
    assert "[worker-1/explorer-2]" in text and "asks to run shell" in text
    assert "[explorer-1] done: 3 step(s), 1.5s, in 100 / out 20 tokens" in text


def test_sse_flattens_subagent_events_and_drops_their_deltas():
    assert subagent_frame(wrap(TextDelta("x"))) is None
    assert subagent_frame(wrap(ApprovalRequested(ToolCall("t", "shell", {})))) is None
    nested = SubagentEvent("c1", "worker-1", "worker", 1,
                           wrap(ToolCallStarted(ToolCall("t1", "grep", {"pattern": "x"})), "explorer-2", 2))
    frame = subagent_frame(nested)
    assert frame == {"agent": "worker-1/explorer-2", "role": "explorer", "depth": 2, "call_id": "c1",
                     "name": "tool_call_started",
                     "event": {"call": {"id": "t1", "name": "grep", "input": {"pattern": "x"}}}}
    stream = EventStream()
    stream.publish(wrap(TextDelta("x")))
    stream.publish(nested)
    assert stream._queue.qsize() == 1


async def test_otel_nests_subagent_spans_under_the_spawn_call():
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from tracecode.adapters.observability.otel_tracer import OtelTraceExporter
    from tracecode.adapters.tools import SpawnAgentTool
    from tracecode.application import SubagentRunner
    from tracecode.domain import PermissionPolicy, ToolOutput, ToolSpec

    class Look:
        spec = ToolSpec("look", "look", {"type": "object"}, Effect.READ_ONLY)

        async def run(self, input, ctx):
            return ToolOutput("seen")

    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    clock = ManualClock()
    tracer = Tracer([OtelTraceExporter(provider)], clock=clock)
    llm = FakeLLM([call_tools(("spawn_agent", {"task": "t", "role": "explorer"})), call_tools(("look", {})),
                   reply("report"), reply("done")], clock=clock)
    events = FanoutSink(tracer)
    policy = PermissionPolicy()
    runner = SubagentRunner(llm, [Look()], policy=policy, approval=None, events=events, clock=clock,
                            limits=DelegationLimits())
    loop = AgentLoop(llm, ToolRegistry([Look(), SpawnAgentTool(runner)]), events=events, clock=clock, policy=policy)
    await loop.run_turn(Session(), "go")

    spans = memory.get_finished_spans()
    assert len({s.context.trace_id for s in spans}) == 1
    by_id = {s.context.span_id: s for s in spans}
    sub = next(s for s in spans if s.name == SUBAGENT)
    spawn_call = by_id[sub.parent.span_id]
    assert spawn_call.name == "tool_call" and spawn_call.attributes["tracecode.tool"] == "spawn_agent"
    look = next(s for s in spans if s.name == "tool_call" and s.attributes["tracecode.tool"] == "look")
    assert look.parent.span_id == sub.context.span_id
    child_calls = [s for s in spans if s.name == "model_call" and s.parent.span_id == sub.context.span_id]
    assert len(child_calls) == 2


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_agent_settings_add_change_and_remove_roles(tmp_path):
    user, project = tmp_path / "u.json", tmp_path / "p.json"
    write(user, {"agents": {"max_concurrent": 2, "roles": {
        "tester": {"description": "runs tests", "prompt": "Role: tester.", "tools": ["shell", "read_file"],
                   "max_steps": 8},
        "explorer": {"max_steps": 5}}}})
    write(project, {"agents": {"max_depth": 2, "roles": {"worker": None}}})
    settings = load_agent_settings([user, project, tmp_path / "missing.json"])
    assert settings.limits == DelegationLimits(max_depth=2, max_concurrent=2)
    assert sorted(settings.roles) == ["explorer", "reviewer", "tester"]
    assert settings.roles["tester"].tools == {"shell", "read_file"} and settings.roles["tester"].max_steps == 8
    assert settings.roles["explorer"].max_steps == 5 and settings.roles["explorer"].effects == {Effect.READ_ONLY}


@pytest.mark.parametrize("content, fragment", [
    ({"agents": []}, "'agents' must be an object"),
    ({"agents": {"depth": 1}}, "unknown agents settings"),
    ({"agents": {"max_concurrent": 0}}, "max_concurrent"),
    ({"agents": {"roles": {"new": {"prompt": "p"}}}}, "needs 'description' and 'prompt'"),
    ({"agents": {"roles": {"new": {"description": "d", "prompt": "p", "effects": ["telepathy"]}}}}, "telepathy"),
    ({"agents": {"roles": {"explorer": {"colour": "red"}}}}, "unknown keys"),
])
def test_invalid_agent_settings(tmp_path, content, fragment):
    path = tmp_path / "s.json"
    write(path, content)
    with pytest.raises(ValueError, match=fragment):
        load_agent_settings([path])


def test_build_agent_registers_spawn_agent_with_subagent_hooks(tmp_path):
    from tracecode.adapters.observability import PermissionAuditLog
    from tracecode.application import DELEGATION_NOTE, ToolOutputOffloader

    cfg = Config(home=tmp_path / "home", workspace=tmp_path, memory=False)
    agent = build_agent(cfg, llm=FakeLLM([]))
    spawn = agent.registry.get("spawn_agent")
    assert spawn is not None and DELEGATION_NOTE.strip() in agent.context.build(Session()).system
    runner = spawn.runner
    assert runner.policy is agent.policy and runner.events is agent.events and runner.llm is agent.llm
    assert [type(h) for h in runner.hooks] == [ToolOutputOffloader, PermissionAuditLog]
    assert "spawn_agent" not in {t.spec.name for t in runner.tools}
    assert runner.context_window == agent.context_window and runner.compactor is agent.compactor

    off = build_agent(Config(home=tmp_path / "home", workspace=tmp_path, memory=False, agents=False),
                      llm=FakeLLM([]))
    assert off.registry.get("spawn_agent") is None and "spawn_agent" not in off.context.build(Session()).system
    write(tmp_path / ".tracecode" / "settings.json", {"agents": {"max_depth": 0}})
    assert build_agent(cfg, llm=FakeLLM([])).registry.get("spawn_agent") is None


def test_agents_flag(monkeypatch):
    monkeypatch.delenv("TRACECODE_AGENTS", raising=False)
    assert load_config([])[0].agents and not load_config(["--no-agents"])[0].agents
    monkeypatch.setenv("TRACECODE_AGENTS", "off")
    assert not load_config([])[0].agents
