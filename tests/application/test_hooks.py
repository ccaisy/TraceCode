"""Phase 4 hook pipeline: before_model / before_tool / after_tool / turn_end / drain."""

from tracecode.adapters.llm.fake_llm import FakeLLM, ManualClock, call_tools, reply
from tracecode.application import (
    AgentLoop,
    ApprovalAnswer,
    Hook,
    ModelRequest,
    OffloadConfig,
    ToolOutputOffloader,
    ToolRegistry,
    Tracer,
)
from tracecode.application.trace_analysis import build_timeline, turn_stats
from tracecode.domain import (
    Decision,
    Effect,
    Message,
    Notice,
    Session,
    ToolCallDenied,
    ToolCallFinished,
    ToolOutput,
    ToolSpec,
    TurnOutcome,
)

SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}


class Tool:
    def __init__(self, name="echo", effect=Effect.READ_ONLY, size=0, offload=True):
        self.spec = ToolSpec(name, name, SCHEMA, effect, offload=offload)
        self.size, self.calls = size, 0

    async def run(self, input, ctx):
        self.calls += 1
        return ToolOutput("line\n" * (self.size // 5) if self.size else f"{self.spec.name}:{input['x']}")


class Sink:
    def __init__(self):
        self.events = []

    def publish(self, e):
        self.events.append(e)

    def of(self, kind):
        return [e for e in self.events if isinstance(e, kind)]


class Recorder(Hook):
    def __init__(self, block=None):
        self.block = block
        self.checks, self.ends, self.drained, self.steps = [], [], False, []

    async def before_model(self, session, request, step):
        self.steps.append(step)
        return ModelRequest(request.system + " [hooked]", request.messages, request.tools)

    async def before_tool(self, check):
        self.checks.append(check)
        return self.block

    async def turn_end(self, session, start_index, result):
        self.ends.append((start_index, result.outcome))

    async def drain(self):
        self.drained = True


class Store:
    def __init__(self):
        self.saved = {}

    def save(self, call_id, content):
        self.saved[call_id] = content
        return f".tracecode/outputs/{call_id}.txt"


class Approver:
    def __init__(self, answer):
        self.answer = answer

    async def ask(self, call, spec):
        return self.answer


async def test_hooks_see_every_stage_and_can_rewrite_the_request():
    hook = Recorder()
    llm = FakeLLM([call_tools(("echo", {"x": "1"})), reply("done")])
    loop = AgentLoop(llm, ToolRegistry([Tool()]), hooks=[hook])
    s = Session()
    await loop.run_turn(s, "go")
    await loop.drain()
    assert hook.steps == [1, 2] and all(r.system.endswith("[hooked]") for r in llm.requests)
    assert "[hooked]" not in loop.context.build(s).system  # never stored, never in the frozen prompt
    check, = hook.checks
    assert (check.decision, check.decided_by, check.session_id) == (Decision.ALLOW, "auto", s.id)
    assert hook.ends == [(0, TurnOutcome.DONE)] and hook.drained


async def test_before_tool_can_block_an_allowed_call_and_sees_denials():
    hook = Recorder(block="not on Fridays")
    sink = Sink()
    write = Tool("write", Effect.WRITES)
    llm = FakeLLM([call_tools(("echo", {"x": "1"}), ("write", {"x": "2"})), reply("ok")])
    loop = AgentLoop(llm, ToolRegistry([Tool(), write]), hooks=[hook], events=sink,
                     approval=Approver(ApprovalAnswer.DENY))
    s = Session()
    await loop.run_turn(s, "go")
    results = s.messages[2].tool_results
    assert results[0].is_error and "not on Fridays" in results[0].content
    assert results[1].is_error and "declined" in results[1].content  # the user's denial wins
    assert [(c.decision, c.decided_by) for c in hook.checks] == [(Decision.ALLOW, "auto"), (Decision.DENY, "user")]
    assert [d.by for d in sink.of(ToolCallDenied)] == ["hook", "user"]
    assert write.calls == 0


async def test_a_failing_hook_is_reported_once_and_skipped():
    class Broken(Hook):
        async def after_tool(self, call, spec, output):
            raise OSError("disk full")

    sink = Sink()
    llm = FakeLLM([call_tools(("echo", {"x": "1"})), call_tools(("echo", {"x": "2"})), reply("done")])
    loop = AgentLoop(llm, ToolRegistry([Tool()]), hooks=[Broken()], events=sink)
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.DONE and s.messages[2].tool_results[0].content == "echo:1"
    notices = [n.message for n in sink.of(Notice)]
    assert len(notices) == 1 and "Broken.after_tool" in notices[0] and "disk full" in notices[0]


async def test_offloader_keeps_large_outputs_out_of_the_context():
    store = Store()
    sink = Sink()
    clock = ManualClock()
    tracer = Tracer(clock=clock)
    big, paged = Tool("big", size=20_000), Tool("read", size=20_000, offload=False)
    llm = FakeLLM([call_tools(("big", {"x": "1"}), ("read", {"x": "2"})), reply("done")])

    class Both:
        def publish(self, e):
            sink.publish(e)
            tracer.publish(e)

    loop = AgentLoop(llm, ToolRegistry([big, paged]), events=Both(), clock=clock,
                     hooks=[ToolOutputOffloader(store, OffloadConfig(threshold_chars=5000, head_chars=500,
                                                                     tail_chars=200))])
    s = Session()
    await loop.run_turn(s, "go")
    offloaded, untouched = s.messages[2].tool_results
    call_id = s.messages[1].tool_calls[0].id
    assert store.saved[call_id] == "line\n" * 4000
    assert len(offloaded.content) < 1200 and f".tracecode/outputs/{call_id}.txt" in offloaded.content
    assert offloaded.content.startswith("line\n") and "20,000 characters" in offloaded.content
    assert len(untouched.content) == 20_000  # offload=False (read_file pages its own output)
    finished = sink.of(ToolCallFinished)
    assert finished[0].raw_chars == 20_000 and finished[1].raw_chars is None
    stats = turn_stats(tracer.last_trace, {})
    assert stats.offloaded == 1 and stats.offloaded_chars == 20_000 - len(offloaded.content)
    timeline = build_timeline(tracer.last_trace, s.messages)
    assert any("sent to the model" in d for e in timeline for d in e.details)


async def test_curator_style_turn_end_only_after_normal_turns():
    hook = Recorder()
    loop = AgentLoop(FakeLLM([reply("a")]), ToolRegistry(), hooks=[hook])
    s = Session()
    await loop.run_turn(s, Message.user_text("one"))
    assert hook.ends == [(0, TurnOutcome.DONE)]
