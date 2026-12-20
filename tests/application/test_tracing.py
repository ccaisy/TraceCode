import asyncio
import itertools

import pytest

from tracecode.adapters.llm.fake_llm import Fail, FakeLLM, ManualClock, Slow, call_tools, reply
from tracecode.application import (
    AgentLoop,
    ApprovalAnswer,
    FanoutSink,
    LLMError,
    ModelResponse,
    ToolRegistry,
    Tracer,
    build_timeline,
    summarize,
)
from tracecode.domain import (
    Decision,
    Effect,
    Message,
    ModelCallFailed,
    ModelCallFinished,
    ModelCallStarted,
    ModelPrice,
    Notice,
    PermissionPolicy,
    PermissionRule,
    RetryPolicy,
    Session,
    StopReason,
    TextBlock,
    ToolCallBlock,
    ToolCallDenied,
    ToolCallInvalid,
    ToolOutput,
    ToolSpec,
    TurnOutcome,
    TurnStarted,
    Usage,
)

SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}


class TimedTool:
    """Takes `seconds` on the manual clock; optionally blocks until cancelled."""

    def __init__(self, clock, name="work", seconds=0.0, effect=Effect.READ_ONLY, block=False, fail=False):
        self.spec = ToolSpec(name, name, SCHEMA, effect, permission_key="x")
        self.clock, self.seconds, self.block, self.fail = clock, seconds, block, fail

    async def run(self, input, ctx):
        self.clock.advance(self.seconds)
        if self.block:
            await asyncio.Event().wait()
        return ToolOutput.error("bad") if self.fail else ToolOutput(f"did {input['x']}")


class Approver:
    def __init__(self, clock, answer, wait_s):
        self.clock, self.answer, self.wait_s = clock, answer, wait_s

    async def ask(self, call, spec):
        self.clock.advance(self.wait_s)
        return self.answer


class Recorder:
    def __init__(self):
        self.events, self.traces = [], []

    def publish(self, e):
        self.events.append(e)

    def export(self, trace):
        self.traces.append(trace)


def ids(prefix):
    counter = itertools.count(1)
    return lambda: f"{prefix}{next(counter)}"


def make(script, *tools, approval=None, policy=None, retry=None, parent=None):
    clock = ManualClock()
    tools = [t(clock) if callable(t) and not hasattr(t, "spec") else t for t in tools]
    rec = Recorder()
    tracer = Tracer([rec], clock=clock, new_span_id=ids("s"), new_trace_id=ids("t"), parent_span_id=parent)
    llm = FakeLLM(script, clock=clock)
    loop = AgentLoop(
        llm, ToolRegistry(tools), events=FanoutSink(rec, tracer), clock=clock, sleep=clock.sleep,
        approval=approval(clock) if approval else None, policy=policy, retry=retry or RetryPolicy(jitter=0),
        rng=lambda: 0.5,
    )
    return loop, clock, rec, tracer


def by_name(trace, name):
    return trace.children(name)


async def test_span_tree_and_exact_latencies():
    loop, clock, rec, _ = make(
        [Slow(call_tools(("work", {"x": "a"}), ("work", {"x": "b"})), total_s=0.8),
         Slow(reply("done"), ttft_s=0.3, total_s=1.0)],
        lambda c: TimedTool(c, seconds=0.25),
    )
    done = await loop.run_turn(Session(id="sess"), "go")

    assert done.latency_ms == pytest.approx(800 + 250 + 250 + 1000)  # fake tools advance the clock one by one
    (trace,) = rec.traces
    root = trace.root
    assert (root.name, root.parent_span_id, root.trace_id) == ("turn", None, "t1")
    assert root.attributes["session_id"] == "sess" and root.attributes["message_index"] == 0
    assert root.attributes["outcome"] == "done" and root.attributes["steps"] == 2
    assert {s.parent_span_id for s in trace.spans[1:]} == {root.span_id}
    assert [s.name for s in trace.spans[1:]] == ["model_call", "tool_call", "tool_call", "model_call"]

    first, second = by_name(trace, "model_call")
    assert first.duration_ms == pytest.approx(800) and "ttft_ms" not in first.attributes  # tool-only reply
    assert second.duration_ms == pytest.approx(1000) and second.attributes["ttft_ms"] == pytest.approx(300)
    assert second.attributes["step"] == 2 and second.attributes["stop_reason"] == "end_turn"
    assert second.attributes["input_tokens"] == 10 and second.attributes["model"] == "fake-model"
    assert all(t.duration_ms == pytest.approx(250) and t.attributes["step"] == 1 for t in by_name(trace, "tool_call"))
    # child start offsets follow the fake clock
    assert (second.start_time - root.start_time) == pytest.approx(1.3)

    stats = summarize([trace], {}).turns[0]
    assert stats.ttft_ms == pytest.approx(1300 + 300)
    assert stats.model_ms == pytest.approx(1800) and stats.tool_ms == pytest.approx(500)


class JumpyTool(TimedTool):
    """Steps the wall clock (as an NTP / WSL2 time sync would) without moving monotonic time."""

    async def run(self, input, ctx):
        self.clock._epoch_offset += 5.0
        return await super().run(input, ctx)


async def test_wall_clock_jump_does_not_skew_span_offsets():
    loop, clock, rec, _ = make(
        [Slow(call_tools(("work", {"x": "a"})), total_s=0.5), Slow(reply("done"), total_s=1.0)],
        lambda c: JumpyTool(c, seconds=0.25),
    )
    await loop.run_turn(Session(), "go")
    (trace,) = rec.traces
    tool, (_, second) = by_name(trace, "tool_call")[0], by_name(trace, "model_call")
    assert tool.start_time - trace.root.start_time == pytest.approx(0.5)
    assert second.start_time - trace.root.start_time == pytest.approx(0.75)  # not 5.75


async def test_model_events_carry_served_model_and_failed_attempts():
    served = ModelResponse(reply("ok").message, StopReason.END_TURN, Usage(5, 1), model="fake-model-2026")
    loop, _, rec, _ = make([Slow(Fail(LLMError("busy", retryable=True)), total_s=0.1), served])
    await loop.run_turn(Session(), "go")

    kinds = [type(e).__name__ for e in rec.events if isinstance(e, (ModelCallStarted, ModelCallFailed,
                                                                    ModelCallFinished, TurnStarted))]
    assert kinds == ["TurnStarted", "ModelCallStarted", "ModelCallFailed", "ModelCallStarted", "ModelCallFinished"]
    failed = next(e for e in rec.events if isinstance(e, ModelCallFailed))
    assert failed.will_retry and failed.latency_ms == pytest.approx(100) and "busy" in failed.error

    (trace,) = rec.traces
    bad, good = by_name(trace, "model_call")
    assert bad.status == "error" and bad.attributes["attempt"] == 0 and bad.attributes["will_retry"] is True
    assert good.status == "ok" and good.attributes["attempt"] == 1 and good.attributes["model"] == "fake-model-2026"
    (retry,) = trace.root.events
    assert retry.name == "retry" and retry.attributes["delay_s"] == 1.0
    # the backoff sleep advanced the clock between the attempts
    assert good.start_time - bad.start_time == pytest.approx(1.1)


async def test_non_retryable_failure_ends_trace_with_error():
    loop, _, rec, _ = make([Fail(LLMError("bad request"))])
    with pytest.raises(LLMError):
        await loop.run_turn(Session(), "go")
    (trace,) = rec.traces
    assert trace.root.status == "error" and trace.root.attributes["outcome"] == "error"
    (call,) = by_name(trace, "model_call")
    assert call.status == "error" and call.attributes["will_retry"] is False


async def test_approval_wait_and_denials():
    rules = (PermissionRule.parse("write(*secret*)", Decision.DENY),)
    loop, _, rec, _ = make(
        [call_tools(("write", {"x": "a"}), ("write", {"x": "my-secret"}), ("nope", {})), reply("ok")],
        lambda c: TimedTool(c, name="write", effect=Effect.WRITES),
        approval=lambda c: Approver(c, ApprovalAnswer.DENY, wait_s=2.0),
        policy=PermissionPolicy(rules=rules),
    )
    await loop.run_turn(Session(), "go")
    denied = [e for e in rec.events if isinstance(e, ToolCallDenied)]
    assert [d.by for d in denied] == ["user", "rule"]
    assert any(isinstance(e, ToolCallInvalid) and e.name == "nope" for e in rec.events)

    (trace,) = rec.traces
    (approval,) = by_name(trace, "approval")
    assert approval.duration_ms == pytest.approx(2000) and approval.attributes["allowed"] is False
    outcomes = sorted((t.attributes["outcome"], t.attributes.get("denied_by")) for t in by_name(trace, "tool_call"))
    assert outcomes == [("denied", "rule"), ("denied", "user"), ("invalid", None)]

    stats = summarize([trace], {}).turns[0]
    assert (stats.approvals, stats.approvals_denied, stats.tool_denied, stats.tool_errors) == (1, 1, 2, 1)
    assert stats.approval_wait_ms == pytest.approx(2000)


async def test_cancelled_turn_closes_open_spans_and_still_exports():
    loop, clock, rec, _ = make([call_tools(("work", {"x": "a"}))], lambda c: TimedTool(c, block=True, seconds=0.5))
    task = asyncio.create_task(loop.run_turn(Session(), "go"))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (trace,) = rec.traces
    assert trace.root.attributes["outcome"] == TurnOutcome.CANCELLED.value and trace.root.status == "error"
    (tool,) = by_name(trace, "tool_call")
    assert tool.status == "error" and tool.attributes["error"].startswith("unfinished")
    assert tool.duration_ms == pytest.approx(500)


async def test_sub_agent_root_nests_under_parent_span():
    loop, _, rec, _ = make([reply("hi")], parent="outer-span")
    await loop.run_turn(Session(), "go")
    assert rec.traces[0].root.parent_span_id == "outer-span"


async def test_failing_sink_never_breaks_the_turn():
    class Broken:
        calls = 0

        def publish(self, e):
            Broken.calls += 1
            raise OSError("disk full")

    rec = Recorder()
    loop = AgentLoop(FakeLLM([reply("a"), reply("b")]), ToolRegistry([]), events=FanoutSink(Broken(), rec))
    s = Session()
    assert (await loop.run_turn(s, "x")).outcome is TurnOutcome.DONE
    assert (await loop.run_turn(s, "y")).outcome is TurnOutcome.DONE
    notices = [e for e in rec.events if isinstance(e, Notice)]
    assert len(notices) == 1 and "Broken failed" in notices[0].message and "disk full" in notices[0].message
    assert Broken.calls > 2  # the broken sink keeps receiving events


async def test_exporter_failure_surfaces_once_as_notice():
    class BadExporter:
        def export(self, trace):
            raise OSError("read-only")

    rec, good = Recorder(), Recorder()
    tracer = Tracer([BadExporter(), good])
    loop = AgentLoop(FakeLLM([reply("a")]), ToolRegistry([]), events=FanoutSink(rec, tracer))
    await loop.run_turn(Session(), "x")
    assert len(good.traces) == 1  # later exporters still ran
    assert any(isinstance(e, Notice) and "read-only" in e.message for e in rec.events)


# ------------------------------------------------------------------ analysis

PRICE = ModelPrice(input=4.0, output=20.0, cache_read=0.2, cache_write=5.0)


def cached(text, usage, stop=StopReason.END_TURN, tools=()):
    blocks = [TextBlock(text)] + [ToolCallBlock(id=i, name="work", input={"x": i}) for i in tools]
    return ModelResponse(Message("assistant", tuple(blocks), origin="fake"), stop, usage)


async def test_report_cost_cache_by_step_and_rates():
    loop, _, rec, _ = make(
        [cached("", Usage(1000, 100, 0, 900), StopReason.TOOL_USE, tools=("c1", "c2")),
         cached("done", Usage(1200, 50, 900, 300))],
        lambda c: TimedTool(c, fail=False),
    )
    await loop.run_turn(Session(), "go")
    report = summarize(rec.traces, {"fake": PRICE})  # prefix match: "fake-model" -> "fake"
    (turn,) = report.turns
    step1 = (100 * 4 + 900 * 5 + 100 * 20) / 1e6
    step2 = (0 * 4 + 900 * 0.2 + 300 * 5 + 50 * 20) / 1e6
    assert turn.cost == pytest.approx(step1 + step2)
    assert turn.cost_without_cache == pytest.approx((2200 * 4 + 150 * 20) / 1e6)
    by_step = report.cache_by_step()
    assert by_step[1].hit_rate == 0 and by_step[2].hit_rate == pytest.approx(0.75)
    assert report.tool_error_rate == 0 and report.approval_denial_rate is None


async def test_unknown_model_has_no_cost():
    loop, _, rec, _ = make([reply("x")])
    await loop.run_turn(Session(), "go")
    report = summarize(rec.traces, {})
    assert report.cost is None and report.unpriced_models == ("fake-model",)


async def test_timeline_finds_its_turn_in_a_longer_session():
    loop, _, rec, _ = make([reply("one"), reply("two"), Slow(reply("three"), ttft_s=0.1, total_s=0.2)])
    session = Session()
    for prompt in ("first", "second", "third"):
        await loop.run_turn(session, prompt)
    last = rec.traces[-1]
    assert last.root.attributes["message_index"] == 4
    entries = build_timeline(last, session.messages)
    assert [e.kind for e in entries] == ["user", "model_call", "end"]
    assert entries[0].details == ("third",)
    assert "text: three" in entries[1].details


async def test_timeline_maps_tool_inputs_and_results():
    loop, _, rec, _ = make(
        [Slow(call_tools(("work", {"x": "a"}), text="let me look"), total_s=0.5),
         Slow(reply("all done"), ttft_s=0.1, total_s=0.2)],
        lambda c: TimedTool(c, seconds=0.25),
    )
    session = Session()
    await loop.run_turn(session, "please work")
    entries = build_timeline(rec.traces[0], session.messages)
    assert [e.kind for e in entries] == ["user", "model_call", "tool_call", "model_call", "end"]
    assert [e.offset_ms for e in entries] == pytest.approx([0, 0, 500, 750, 950])
    tool = entries[2]
    assert tool.title == "tool_call work -> ok" and tool.duration_ms == pytest.approx(250)
    assert tool.details == ("input: {'x': 'a'}", "result: did a")
    assert "text: let me look" in entries[1].details and any(d.startswith("calls work") for d in entries[1].details)
    assert "text: all done" in entries[3].details
