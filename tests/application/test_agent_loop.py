import asyncio

import pytest

from tracecode.adapters.llm.fake_llm import FakeLLM, call_tools, reply
from tracecode.application import AgentLoop, ApprovalAnswer, ModelResponse, ToolRegistry
from tracecode.domain import (
    Budget,
    Effect,
    Message,
    Session,
    StopReason,
    TextBlock,
    ToolCallBlock,
    ToolCallDenied,
    ToolOutput,
    ToolSpec,
    TurnOutcome,
    Usage,
)

SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"], "additionalProperties": False}


class EchoTool:
    def __init__(self, name="echo", effect=Effect.READ_ONLY, delay=0.0, fail=False):
        self.spec = ToolSpec(name, "echo", SCHEMA, effect)
        self.delay, self.fail, self.calls = delay, fail, []

    async def run(self, input, ctx):
        self.calls.append(dict(input))
        await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("boom")
        return ToolOutput(f"{self.spec.name}:{input['x']}")


class Approver:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    async def ask(self, call, spec):
        self.asked.append(call.name)
        return self.answers.pop(0)


class Sink:
    def __init__(self):
        self.events = []

    def publish(self, e):
        self.events.append(e)


def make(script, *tools, approval=None, budget=None):
    sink = Sink()
    llm = FakeLLM(script)
    loop = AgentLoop(llm, ToolRegistry(tools), approval=approval, events=sink, budget=budget)
    return loop, llm, sink


def last_results(session):
    return session.messages[-1].tool_results


async def test_plain_reply():
    loop, llm, _ = make([reply("hello")])
    s = Session()
    done = await loop.run_turn(s, "hi")
    assert done.outcome is TurnOutcome.DONE and done.steps == 1
    assert [m.role for m in s.messages] == ["user", "assistant"]


async def test_tool_round_trip_and_request_contents():
    tool = EchoTool()
    loop, llm, _ = make([call_tools(("echo", {"x": "1"})), reply("done")], tool)
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.DONE and done.steps == 2
    assert tool.calls == [{"x": "1"}]
    second = llm.requests[1]
    assert second.messages[-1].tool_results[0].content == "echo:1"
    assert [t.name for t in second.tools] == ["echo"]


async def test_parallel_calls_merged_in_one_message_in_order():
    slow, fast = EchoTool("a", delay=0.05), EchoTool("b")
    loop, _, _ = make([call_tools(("a", {"x": "1"}), ("b", {"x": "2"})), reply("ok")], slow, fast)
    s = Session()
    await loop.run_turn(s, "go")
    results = s.messages[2].tool_results
    assert [r.content for r in results] == ["a:1", "b:2"]


@pytest.mark.parametrize(
    "call, fragment",
    [
        (("nope", {"x": "1"}), "Unknown tool 'nope'"),
        (("echo", {"y": 1}), "Invalid input"),
        (("echo", None), "INVALID_JSON"),
    ],
)
async def test_bad_calls_become_error_results(call, fragment):
    tool = EchoTool()
    loop, _, _ = make([call_tools(call), reply("ok")], tool)
    s = Session()
    await loop.run_turn(s, "go")
    r = s.messages[2].tool_results[0]
    assert r.is_error and fragment in r.content
    assert tool.calls == []


async def test_tool_exception_becomes_error_result():
    loop, _, _ = make([call_tools(("echo", {"x": "1"})), reply("ok")], EchoTool(fail=True))
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.DONE
    assert s.messages[2].tool_results[0].content == "RuntimeError: boom"


async def test_denied_approval():
    tool = EchoTool(effect=Effect.DESTRUCTIVE)
    approver = Approver(ApprovalAnswer.DENY)
    loop, _, sink = make([call_tools(("echo", {"x": "1"})), reply("ok")], tool, approval=approver)
    s = Session()
    await loop.run_turn(s, "go")
    assert approver.asked == ["echo"] and tool.calls == []
    assert s.messages[2].tool_results[0].is_error
    assert any(isinstance(e, ToolCallDenied) for e in sink.events)


async def test_allow_always_skips_later_prompts():
    tool = EchoTool(effect=Effect.DESTRUCTIVE)
    approver = Approver(ApprovalAnswer.ALLOW_ALWAYS)
    script = [call_tools(("echo", {"x": "1"})), call_tools(("echo", {"x": "2"})), reply("ok")]
    loop, _, _ = make(script, tool, approval=approver)
    await loop.run_turn(Session(), "go")
    assert approver.asked == ["echo"] and len(tool.calls) == 2


async def test_max_tokens_closes_pending_calls_without_running():
    tool = EchoTool()
    truncated = call_tools(("echo", {"x": "1"}))
    truncated = ModelResponse(truncated.message, StopReason.MAX_TOKENS, Usage())
    loop, _, _ = make([truncated], tool)
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.MAX_TOKENS
    assert tool.calls == [] and last_results(s)[0].is_error
    assert s.pending_tool_calls() == ()


async def test_refusal_is_not_appended():
    refused = ModelResponse(
        Message("assistant", (TextBlock("partial"),)), StopReason.REFUSAL, Usage(), "category=cyber"
    )
    loop, _, _ = make([refused])
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.REFUSAL and done.detail == "category=cyber"
    assert [m.role for m in s.messages] == ["user"]


async def test_budget_exhausted():
    tool = EchoTool()
    script = [call_tools(("echo", {"x": str(i)})) for i in range(5)]
    loop, _, _ = make(script, tool, budget=Budget(max_steps=2))
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.BUDGET_EXHAUSTED and done.steps == 2
    assert s.pending_tool_calls() == ()


async def test_harness_failure_mid_tools_keeps_session_valid():
    class ExplodingApprover:
        async def ask(self, call, spec):
            raise RuntimeError("tty gone")

    tool = EchoTool(effect=Effect.DESTRUCTIVE)
    loop, _, _ = make([call_tools(("echo", {"x": "1"}))], tool, approval=ExplodingApprover())
    s = Session()
    with pytest.raises(RuntimeError):
        await loop.run_turn(s, "go")
    assert s.pending_tool_calls() == ()
    assert last_results(s)[0].is_error
    s.append(Message.user_text("next turn still works"))


async def test_model_error_propagates_with_session_intact():
    class Broken:
        name, model = "broken", "x"

        async def stream(self, request):
            raise RuntimeError("down")
            yield  # pragma: no cover

    loop = AgentLoop(Broken(), ToolRegistry([EchoTool()]))
    s = Session()
    with pytest.raises(RuntimeError):
        await loop.run_turn(s, "go")
    assert [m.role for m in s.messages] == ["user"]
    s.append(Message("assistant", (ToolCallBlock("z", "echo", {"x": "1"}),)))


async def test_rule_based_deny_skips_approval_and_names_the_rule():
    from tracecode.domain import Decision, PermissionPolicy, PermissionRule

    tool = EchoTool(effect=Effect.DESTRUCTIVE)
    approver = Approver()
    sink = Sink()
    policy = PermissionPolicy(rules=(PermissionRule("echo", None, Decision.DENY),))
    loop = AgentLoop(FakeLLM([call_tools(("echo", {"x": "1"})), reply("ok")]), ToolRegistry([tool]),
                     policy=policy, approval=approver, events=sink)
    s = Session()
    await loop.run_turn(s, "go")
    assert approver.asked == [] and tool.calls == []
    assert s.messages[2].tool_results[0].content == "Blocked by the permission rule 'echo'."
