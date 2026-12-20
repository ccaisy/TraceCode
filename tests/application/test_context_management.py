"""Phase 4: compaction (checkpoints, triggers, overflow), reminders and the plan."""

import asyncio
import contextlib
import dataclasses

from tracecode.adapters.llm.fake_llm import Fail, FakeLLM, ManualClock, call_tools, reply
from tracecode.adapters.tools import TodoWriteTool
from tracecode.application import (
    AgentLoop,
    BudgetReminder,
    CompactionConfig,
    Compactor,
    LLMError,
    PlanReminder,
    ToolRegistry,
    Tracer,
    choose_cut,
    context_messages,
)
from tracecode.application.compactor import TRANSCRIPT_SYSTEM
from tracecode.application.trace_analysis import build_timeline, turn_stats
from tracecode.domain import (
    TODO_TOOL,
    Budget,
    Checkpoint,
    CompactionStarted,
    ContextCompacted,
    Effect,
    Message,
    ModelCallFailed,
    Notice,
    ReminderInjected,
    Session,
    TextBlock,
    ToolOutput,
    ToolSpec,
    TurnOutcome,
    Usage,
)

SCHEMA = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}


class BigTool:
    spec = ToolSpec("echo", "echo", SCHEMA, Effect.READ_ONLY)

    def __init__(self, size=400):
        self.size = size

    async def run(self, input, ctx):
        return ToolOutput(f"{input['x']}:" + "y" * self.size)


class Sink:
    def __init__(self):
        self.events = []

    def publish(self, e):
        self.events.append(e)

    def of(self, kind):
        return [e for e in self.events if isinstance(e, kind)]


def usage(resp, input_tokens, output_tokens=20):
    return dataclasses.replace(resp, usage=Usage(input_tokens, output_tokens))


SUMMARY = "## Goal\nEcho things.\n## Completed\nOne echo."


def make(script, *, window=1000, compactor=True, reserve=100, tools=(), **kw):
    sink = Sink()
    clock = ManualClock()
    tracer = Tracer(clock=clock)
    llm = FakeLLM(script)
    comp = Compactor(llm, CompactionConfig(summary_reserve_tokens=reserve)) if compactor else None
    loop = AgentLoop(llm, ToolRegistry([BigTool(), *tools]), events=_Fanout(sink, tracer), compactor=comp,
                     context_window=window, clock=clock, sleep=clock.sleep, **kw)
    return loop, llm, sink, tracer


class _Fanout:
    def __init__(self, *sinks):
        self.sinks = sinks

    def publish(self, e):
        for s in self.sinks:
            s.publish(e)


# ------------------------------------------------------------- the view


def test_view_puts_the_summary_first_and_keeps_roles_alternating():
    s = Session()
    s.append(Message.user_text("go"))
    s.append(Message("assistant", (TextBlock("a"),)))
    s.append(Message.user_text("next"))
    s.add_checkpoint(Checkpoint(2, "SUM"))
    view = context_messages(s)
    assert [m.role for m in view] == ["user"]
    assert "SUM" in view[0].blocks[0].text and view[0].blocks[1].text == "next"  # merged into the prompt
    s.append(Message("assistant", (TextBlock("b"),)))
    s.add_checkpoint(Checkpoint(3, "SUM2"))
    view = context_messages(s)
    assert [m.role for m in view] == ["user", "assistant"] and "SUM2" in view[0].text


def test_choose_cut_keeps_a_recent_tail_and_makes_progress():
    s = Session()
    s.append(Message.user_text("go"))
    for i in range(4):
        s.append(Message("assistant", (TextBlock(f"step {i}"),)))
        s.append(Message.user_text("x" * 400))
    assert choose_cut(s, keep_tokens=10) == len(s)  # nothing fits: fold everything
    cut = choose_cut(s, keep_tokens=250)
    assert 0 < cut < len(s) and s.can_cut_at(cut)
    s.add_checkpoint(Checkpoint(len(s), "all"))
    assert choose_cut(s, keep_tokens=10_000) is None  # nothing new to fold in


# ----------------------------------------------------- automatic trigger


async def test_auto_compaction_folds_history_into_a_checkpoint_and_reuses_the_prefix():
    loop, llm, sink, tracer = make([
        usage(call_tools(("echo", {"x": "1"})), 700),
        reply(SUMMARY),  # the compaction call
        reply("done"),
    ])
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.DONE and done.steps == 2
    # Usage of the summary call counts toward the turn.
    assert done.usage == Usage(700, 20) + Usage(10, 5) + Usage(10, 5)

    first, summarize, after = llm.requests
    # Prefix mode: same system prompt, tools and messages, plus an instruction on the last user message.
    assert summarize.system == first.system and summarize.tools == first.tools
    assert summarize.messages[:2] == tuple(s.messages[:2])
    assert summarize.messages[2].blocks[:-1] == s.messages[2].blocks
    assert "about to be compacted" in summarize.messages[2].blocks[-1].text

    # History is complete; the request after compaction starts with the summary.
    assert len(s) == 4 and s.checkpoint.upto == 1 and s.checkpoint.reason == "auto"
    assert "Echo things." in after.messages[0].text and "<compacted-context>" in after.messages[0].text
    assert "## Latest user request (verbatim)\n> go" in s.checkpoint.summary
    assert after.messages[1:] == tuple(s.messages[1:3])

    started, = sink.of(CompactionStarted)
    event, = sink.of(ContextCompacted)
    assert started.reason == "auto" and started.tokens_before > 750
    assert (event.upto, event.summarized, event.kept, event.mode, event.error) == (1, 1, 2, "prefix", "")
    assert event.tokens_after < event.tokens_before

    trace = tracer.last_trace
    span, = trace.children("compaction")
    assert span.attributes["cache_invalidated"] is True and span.attributes["input_tokens"] == 10
    calls = trace.children("model_call")
    assert "after_compaction" not in calls[0].attributes and calls[1].attributes["after_compaction"] is True
    stats = turn_stats(trace, {})
    assert (stats.compactions, stats.compaction_usage) == (1, Usage(10, 5))
    assert any(e.kind == "compaction" for e in build_timeline(trace, s.messages))


async def test_no_compaction_below_the_threshold():
    loop, llm, sink, _ = make([usage(call_tools(("echo", {"x": "1"})), 100), reply("done")])
    await loop.run_turn(Session(), "go")
    assert len(llm.requests) == 2 and not sink.of(CompactionStarted)


async def test_transcript_mode_when_the_prefix_would_not_fit():
    loop, llm, sink, _ = make([
        usage(call_tools(("echo", {"x": "1"})), 700), reply(SUMMARY), reply("done"),
    ], reserve=100_000)
    s = Session()
    await loop.run_turn(s, "go")
    summarize = llm.requests[1]
    assert summarize.system == TRANSCRIPT_SYSTEM and summarize.tools == ()
    assert "<transcript>" in summarize.messages[0].text and "USER: go" in summarize.messages[0].text
    assert sink.of(ContextCompacted)[0].mode == "transcript"


async def test_a_failed_summary_leaves_the_session_alone_and_is_not_retried_every_step():
    loop, llm, sink, _ = make([
        usage(call_tools(("echo", {"x": "1"})), 700),
        Fail(LLMError("bad request")),  # summary call fails, not retryable
        usage(call_tools(("echo", {"x": "2"})), 800),
        reply("done"),
    ])
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.DONE and s.checkpoint is None
    failed, = sink.of(ContextCompacted)
    assert "bad request" in failed.error and len(llm.requests) == 4


# ------------------------------------------------------------- overflow


def overflow():
    return Fail(LLMError("prompt is too long: 250000 tokens > 200000 maximum", context_overflow=True))


async def test_overflow_compacts_once_and_retries_the_step():
    loop, llm, sink, tracer = make([call_tools(("echo", {"x": "1"})), overflow(), reply(SUMMARY), reply("done")],
                                   window=None)
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.DONE and done.steps == 2
    assert s.checkpoint.reason == "overflow"
    assert "<compacted-context>" in llm.requests[-1].messages[0].text
    failed, = sink.of(ModelCallFailed)
    assert not failed.will_retry
    assert [sp.status for sp in tracer.last_trace.children("model_call")] == ["ok", "error", "ok"]


async def test_overflow_without_compaction_ends_the_turn_cleanly():
    loop, llm, sink, _ = make([call_tools(("echo", {"x": "1"})), overflow()], compactor=False)
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.CONTEXT_OVERFLOW and done.steps == 1
    assert s.pending_tool_calls() == () and s.messages[-1].tool_results
    assert any("context window" in n.message for n in sink.of(Notice))


async def test_a_second_overflow_in_the_same_step_gives_up():
    loop, _, _, _ = make([call_tools(("echo", {"x": "1"})), overflow(), reply(SUMMARY), overflow()], window=None)
    done = await loop.run_turn(Session(), "go")
    assert done.outcome is TurnOutcome.CONTEXT_OVERFLOW


async def test_simulated_window_rejects_large_prompts_without_counting_them():
    loop, _, sink, _ = make([usage(reply("hi"), 600)], window=500, compactor=False, simulate_window=True)
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.CONTEXT_OVERFLOW and done.usage == Usage()
    assert len(s) == 1  # the over-long reply never reached the session
    assert "simulated" in sink.of(ModelCallFailed)[0].error


async def test_manual_compaction_between_turns():
    loop, llm, sink, tracer = make([reply("hello"), reply(SUMMARY), reply(SUMMARY)], window=None)
    s = Session()
    await loop.run_turn(s, "hi")
    event = await loop.compact(s)
    # The recent tail (the reply) fits the keep budget, so it stays verbatim after the summary.
    assert event is not None and event.reason == "manual" and s.checkpoint.upto == 1
    # The summary call got a fresh user message, since the turn ended with the assistant.
    assert llm.requests[1].messages[-1].role == "user"
    assert tracer.last_trace.root.name == "compaction"
    assert (await loop.compact(s)).upto == 2  # again: now the tail is folded in too
    assert await loop.compact(s) is None  # nothing left to fold, no model call
    assert len(llm.requests) == 3


async def test_estimate_uses_reported_usage_plus_what_was_appended():
    loop, _, _, _ = make([usage(call_tools(("echo", {"x": "1"})), 300, 40), reply("done")], window=None)
    s = Session()
    await loop.run_turn(s, "go")
    # After the last call (input 10, output 5) only the final reply was appended.
    assert loop.estimate_next_request(s) == 15


# ------------------------------------------------------------- reminders


async def test_budget_reminders_go_into_tool_result_messages():
    script = [call_tools(("echo", {"x": str(i)})) for i in range(4)] + [reply("done")]
    loop, _, sink, tracer = make(script, compactor=False, budget=Budget(max_steps=5),
                                 reminders=[BudgetReminder(warn_at=3)])
    s = Session()
    done = await loop.run_turn(s, "go")
    assert done.outcome is TurnOutcome.DONE
    reminders = {i: [b.text for b in m.blocks if isinstance(b, TextBlock)] for i, m in enumerate(s.messages)
                 if m.role == "user" and m.tool_results}
    texts = [t for ts in reminders.values() for t in ts]
    assert len(texts) == 2 and all(t.startswith("<system-reminder>") for t in texts)
    assert "Only 3 model calls are left" in texts[0] and "last model call" in texts[1]
    assert [e.step for e in sink.of(ReminderInjected)] == [2, 4]
    assert turn_stats(tracer.last_trace, {}).reminders == 2


def todo(*items):
    return (TODO_TOOL, {"items": [{"content": c, "status": st} for c, st in items]})


async def test_plan_reminders_at_the_next_prompt_and_when_stale():
    script = [
        call_tools(todo(("read", "in_progress"), ("fix", "pending"))),
        call_tools(("echo", {"x": "1"})),
        call_tools(("echo", {"x": "2"})),
        reply("paused"),
        reply("ok"),
    ]
    loop, _, sink, _ = make(script, compactor=False, tools=[TodoWriteTool()],
                            reminders=[PlanReminder(stale_after=2, nudge_after=0)])
    s = Session()
    await loop.run_turn(s, "work")
    stale = [m for m in s.messages if m.role == "user" and "Plan check" in m.text]
    assert len(stale) == 1 and "[>] read" in stale[0].text
    await loop.run_turn(s, "continue")
    prompt = s.messages[-2]
    assert prompt.blocks[0].text == "continue" and "Current plan (0/2 done)" in prompt.blocks[1].text
    assert {e.source for e in sink.of(ReminderInjected)} == {"plan"}


async def test_compaction_keeps_the_open_plan_in_the_summary():
    loop, _, _, _ = make([
        usage(call_tools(todo(("read", "done"), ("fix", "in_progress"))), 760),
        reply(SUMMARY), reply("done"),
    ], tools=[TodoWriteTool()])
    s = Session()
    await loop.run_turn(s, "go")
    assert "## Plan (todo_write, as last written)\n[x] read\n[>] fix" in s.checkpoint.summary


async def test_cancelling_during_compaction_leaves_no_checkpoint():
    gate = asyncio.Event()

    class SlowLLM(FakeLLM):
        async def stream(self, request):
            if len(self.requests) == 1:
                self.requests.append(request)
                await gate.wait()
            async for e in super().stream(request):
                yield e

    clock = ManualClock()
    llm = SlowLLM([usage(call_tools(("echo", {"x": "1"})), 700)])
    loop = AgentLoop(llm, ToolRegistry([BigTool()]), compactor=Compactor(llm, CompactionConfig(
        summary_reserve_tokens=100)), context_window=1000, clock=clock)
    s = Session()
    task = asyncio.ensure_future(loop.run_turn(s, "go"))
    while len(llm.requests) < 2:
        await asyncio.sleep(0)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert s.checkpoint is None and s.pending_tool_calls() == ()
