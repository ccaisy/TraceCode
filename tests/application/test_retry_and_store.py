import pytest

from tracecode.adapters.llm.fake_llm import Fail, FakeLLM, call_tools, reply
from tracecode.application import AgentLoop, LLMError, ToolRegistry
from tracecode.domain import (
    ModelRetrying,
    Notice,
    RetryPolicy,
    Session,
    TextDelta,
    ToolOutput,
    ToolSpec,
    TurnFinished,
    TurnOutcome,
)


class Sink:
    def __init__(self):
        self.events = []

    def publish(self, e):
        self.events.append(e)

    def of(self, kind):
        return [e for e in self.events if isinstance(e, kind)]


class Sleeps:
    def __init__(self):
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)


class Echo:
    spec = ToolSpec("echo", "echo", {"type": "object"})

    async def run(self, input, ctx):
        return ToolOutput("ok")


class MemoryStore:
    def __init__(self, fail=False):
        self.snapshots, self.fail = [], fail

    def sync(self, session):
        if self.fail:
            raise OSError("disk full")
        self.snapshots.append(len(session))


def make(script, *, retry=None, store=None):
    sink, sleeps = Sink(), Sleeps()
    llm = FakeLLM(script)
    loop = AgentLoop(
        llm, ToolRegistry([Echo()]), events=sink, retry=retry or RetryPolicy(jitter=0),
        store=store, sleep=sleeps, rng=lambda: 0.5,
    )
    return loop, llm, sink, sleeps


def busy(**kw):
    return LLMError("overloaded", retryable=True, **kw)


class TestRetry:
    async def test_recovers_after_retryable_errors(self):
        loop, llm, sink, sleeps = make([Fail(busy()), Fail(busy(retry_after=9)), reply("done")])
        s = Session()
        done = await loop.run_turn(s, "go")
        assert done.outcome is TurnOutcome.DONE and done.steps == 1
        assert sleeps.calls == [1.0, 9.0]  # backoff, then the server's Retry-After
        assert [(e.attempt, e.partial_output) for e in sink.of(ModelRetrying)] == [(1, False), (2, False)]
        assert [m.role for m in s.messages] == ["user", "assistant"]  # one reply, no duplicates
        assert len(llm.requests) == 3 and llm.requests[0] == llm.requests[2]

    async def test_partial_output_is_flagged(self):
        loop, _, sink, _ = make([Fail(busy(), partial_text="Hel"), reply("Hello")])
        await loop.run_turn(Session(), "go")
        assert [e.text for e in sink.of(TextDelta)] == ["Hel", "Hello"]
        assert sink.of(ModelRetrying)[0].partial_output is True

    async def test_non_retryable_error_is_raised_immediately(self):
        loop, _, sink, sleeps = make([Fail(LLMError("bad request")), reply("never")])
        s = Session()
        with pytest.raises(LLMError):
            await loop.run_turn(s, "go")
        assert sleeps.calls == [] and sink.of(TurnFinished)[0].outcome is TurnOutcome.ERROR
        assert [m.role for m in s.messages] == ["user"]

    async def test_gives_up_after_max_retries(self):
        loop, _, sink, sleeps = make([Fail(busy()) for _ in range(3)], retry=RetryPolicy(max_retries=2, jitter=0))
        with pytest.raises(LLMError):
            await loop.run_turn(Session(), "go")
        assert sleeps.calls == [1.0, 2.0] and len(sink.of(ModelRetrying)) == 2

    async def test_retry_mid_turn_keeps_tool_history(self):
        loop, _, _, _ = make([call_tools(("echo", {})), Fail(busy()), reply("done")])
        s = Session()
        done = await loop.run_turn(s, "go")
        assert done.outcome is TurnOutcome.DONE and done.steps == 2
        assert [m.role for m in s.messages] == ["user", "assistant", "user", "assistant"]


class TestStore:
    async def test_session_is_synced_during_and_after_the_turn(self):
        store = MemoryStore()
        loop, _, _, _ = make([call_tools(("echo", {})), reply("done")], store=store)
        s = Session()
        await loop.run_turn(s, "go")
        # top of step 1 (user msg), top of step 2 (+ call + results), and the final sync
        assert store.snapshots == [1, 3, 4]

    async def test_session_is_synced_when_the_turn_fails(self):
        store = MemoryStore()
        loop, _, _, _ = make([Fail(LLMError("bad request"))], store=store)
        with pytest.raises(LLMError):
            await loop.run_turn(Session(), "go")
        assert store.snapshots[-1] == 1

    async def test_store_failure_is_reported_once_and_does_not_break_the_turn(self):
        loop, _, sink, _ = make([call_tools(("echo", {})), reply("done")], store=MemoryStore(fail=True))
        done = await loop.run_turn(Session(), "go")
        assert done.outcome is TurnOutcome.DONE
        notices = [n.message for n in sink.of(Notice)]
        assert len(notices) == 1 and "disk full" in notices[0]
