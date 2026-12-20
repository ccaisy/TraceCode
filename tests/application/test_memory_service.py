import asyncio
import itertools

import pytest

from tracecode.adapters.embedding import HashingEmbedding
from tracecode.adapters.llm.fake_llm import FakeLLM, ManualClock, reply
from tracecode.adapters.memory import InMemoryMemoryStore
from tracecode.adapters.tools import RememberTool
from tracecode.application import (
    AgentLoop,
    FanoutSink,
    InjectedContext,
    MemoryConfig,
    MemoryContextProvider,
    MemoryNotFoundError,
    MemoryRejectedError,
    MemoryService,
    ToolRegistry,
    Tracer,
    build_timeline,
    format_memory_block,
    injected_ids,
    memory_system_note,
)
from tracecode.application.ports import ToolContext
from tracecode.application.trace_analysis import turn_stats
from tracecode.domain import (
    Checkpoint,
    ContextInjected,
    MemoryInvariantError,
    MemoryKind,
    MemoryScope,
    MemoryStatus,
    Message,
    Notice,
    Provenance,
    Session,
    TextBlock,
    TurnFinished,
    TurnOutcome,
)

DAY = 86_400.0


class Sink:
    def __init__(self):
        self.events = []

    def publish(self, e):
        self.events.append(e)


class BrokenEmbedding:
    name, dim = "broken", 4

    def __init__(self):
        self.fail = True

    async def embed(self, texts):
        if self.fail:
            raise ConnectionError("down")
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


def service(store=None, *, clock=None, embedder=None, workspace="ws1", notify=None, privacy=None, **cfg):
    ids = (f"m{i:03d}" for i in itertools.count(1))
    extra = {} if privacy is None else {"privacy": privacy}
    return MemoryService(
        store or InMemoryMemoryStore(), user_id="u1", workspace_id=workspace, clock=clock or ManualClock(),
        embedder=embedder, config=MemoryConfig(**cfg), new_id=lambda: next(ids), notify=notify, **extra,
    )


class TestWrites:
    async def test_remember_normalizes_and_defaults_scope_by_kind(self):
        svc = service()
        fact = await svc.remember("  prefers   pytest\n over unittest ", MemoryKind.PREFERENCE)
        proc = await svc.remember("run `make test` before pushing", MemoryKind.PROCEDURE)
        assert fact.content == "prefers pytest over unittest"
        assert fact.scope is MemoryScope.USER and fact.workspace_id is None
        assert proc.scope is MemoryScope.WORKSPACE and proc.workspace_id == "ws1"

    async def test_workspace_scope_needs_a_workspace(self):
        with pytest.raises(MemoryInvariantError):
            await service(workspace=None).remember("x", MemoryKind.PROCEDURE)

    async def test_remember_embeds_content(self):
        emb = HashingEmbedding()
        store = InMemoryMemoryStore()
        await service(store, embedder=emb).remember("prefers pytest")
        assert emb.calls == [["prefers pytest"]]
        assert "m001" in store.vectors

    async def test_revise_supersedes_and_inherits_kind_scope(self):
        clock = ManualClock()
        svc = service(clock=clock)
        old = await svc.remember("uses Python 3.11", MemoryKind.FACT, importance=0.8)
        clock.advance(10 * DAY)
        closed, new = await svc.revise(old.id, "uses Python 3.12")
        assert closed.status is MemoryStatus.SUPERSEDED and closed.superseded_by == new.id
        assert (new.kind, new.scope, new.importance) == (MemoryKind.FACT, MemoryScope.USER, 0.8)
        assert [m.id for m in await svc.history(new.id)] == [old.id, new.id]
        with pytest.raises(MemoryNotFoundError):
            await svc.revise("missing", "x")

    async def test_forget_is_soft_purge_is_hard(self):
        svc = service()
        a = await svc.remember("likes tabs")
        await svc.forget(a.id)
        assert (await svc.get(a.id)).status is MemoryStatus.RETRACTED
        assert await svc.recall("tabs") == []
        await svc.restore(a.id)
        assert [r.item.id for r in await svc.recall("tabs")] == [a.id]
        assert await svc.purge(a.id) == 1
        assert await svc.get(a.id) is None

    async def test_purge_all_workspace_only(self):
        svc = service()
        await svc.remember("user level")
        await svc.remember("ws level", MemoryKind.PROCEDURE)
        assert await svc.purge_all(workspace_only=True) == 1
        assert [m.content for m in await svc.list()] == ["user level"]

    async def test_resolve_by_unique_prefix(self):
        svc = service()
        ids = iter(["abcd1111", "abcd2222"])
        svc._new_id = lambda: next(ids)
        await svc.remember("one")
        await svc.remember("two")
        assert (await svc.resolve("abcd1")).content == "one"
        assert await svc.resolve("abcd") is None  # ambiguous
        assert await svc.resolve("abc") is None  # too short for prefix matching

    async def test_reindex_reembeds_active_memories(self):
        store = InMemoryMemoryStore()
        await service(store).remember("prefers pytest")
        emb = HashingEmbedding()
        assert await service(store, embedder=emb).reindex() == 1
        assert "m001" in store.vectors


class TestRecall:
    async def test_fuses_channels_and_reports_them(self):
        svc = service(embedder=HashingEmbedding())
        await svc.remember("prefers pytest fixtures")
        await svc.remember("deploy with docker compose")
        recalled = await svc.recall("pytest")
        assert recalled[0].item.content == "prefers pytest fixtures"
        assert recalled[0].channels == ("bm25", "vector")
        assert recalled[0].score > recalled[-1].score

    async def test_channel_weights_ablation(self):
        svc = service(channel_weights={"bm25": 1.0, "vector": 0.0}, embedder=HashingEmbedding())
        await svc.remember("prefers pytest")
        await svc.remember("deploy with docker")
        assert [r.item.content for r in await svc.recall("pytest")] == ["prefers pytest"]

    async def test_importance_and_recency_break_ties(self):
        clock = ManualClock()
        svc = service(clock=clock)
        await svc.remember("pytest note old", importance=0.5)
        clock.advance(90 * DAY)
        await svc.remember("pytest note new", importance=0.5)
        assert [r.item.content for r in await svc.recall("pytest note")][0] == "pytest note new"

    async def test_as_of_recalls_history(self):
        clock = ManualClock()
        svc = service(clock=clock)
        start = clock.wall()
        old = await svc.remember("prefers unittest")
        clock.advance(30 * DAY)
        await svc.revise(old.id, "prefers pytest")
        now_hits = [r.item.content for r in await svc.recall("prefers")]
        past_hits = [r.item.content for r in await svc.recall("prefers", as_of=start + DAY)]
        assert now_hits == ["prefers pytest"]
        assert past_hits == ["prefers unittest"]

    async def test_embedding_failure_degrades_to_keywords_and_notifies_transitions(self):
        notes = []
        emb = BrokenEmbedding()
        svc = service(embedder=emb, notify=notes.append)
        await svc.remember("prefers pytest")
        assert [r.item.content for r in await svc.recall("pytest")] == ["prefers pytest"]
        assert len(notes) == 1 and "keyword-only" in notes[0]
        emb.fail = False
        await svc.recall("pytest")
        assert notes[-1] == "embedding available again"


class TestInjection:
    async def test_block_format_has_ids_and_valid_time(self):
        clock = ManualClock()
        svc = service(clock=clock)
        item = await svc.remember("uses Python 3.12", valid_from=clock.wall() - 45 * DAY)
        block = format_memory_block([item])
        assert block.startswith("\n\n<memory>\n")
        assert f"[mem:{item.id}] fact (since " in block
        assert block.endswith("</memory>")

    async def test_provider_skips_memories_already_in_session(self):
        svc = service()
        a = await svc.remember("prefers pytest")
        provider = MemoryContextProvider(svc)
        session = Session()
        first = await provider.provide(session, "write tests with pytest")
        assert first.item_ids == (a.id,)
        session.append(Message("user", (TextBlock("write tests"), TextBlock(first.text))))
        assert injected_ids(session) == {a.id}
        assert await provider.provide(session, "more pytest tests") is None
        assert (await svc.get(a.id)).last_used_at is not None
        # Once the block is folded into a compaction summary the model no longer sees it,
        # so the memory may be injected again (phase 4).
        session.append(Message("assistant", (TextBlock("ok"),)))
        session.add_checkpoint(Checkpoint(1, "summary"))
        assert injected_ids(session) == set()
        assert (await provider.provide(session, "more pytest tests")).item_ids == (a.id,)

    async def test_provider_respects_inject_switch_and_empty_text(self):
        svc = service(inject=False)
        await svc.remember("prefers pytest")
        assert await MemoryContextProvider(svc).provide(Session(), "pytest") is None
        assert await MemoryContextProvider(service()).provide(Session(), "   ") is None


class TestAgentLoopIntegration:
    async def test_cross_session_preference_reaches_the_model_in_the_user_message(self):
        """3a acceptance, offline: a preference stored in session A shows up in session B."""
        store = InMemoryMemoryStore()
        svc_a = service(store)
        await svc_a.remember("prefers pytest over unittest", MemoryKind.PREFERENCE)

        clock = ManualClock()
        sink = Sink()
        llm = FakeLLM([reply("ok")], clock=clock)
        provider = MemoryContextProvider(service(store, clock=clock))
        loop = AgentLoop(llm, ToolRegistry(), events=sink, clock=clock, context_providers=[provider])
        session_b = Session()
        await loop.run_turn(session_b, "write a unittest or pytest test for add()")

        request = llm.requests[0]
        user = request.messages[0]
        assert user.blocks[0].text == "write a unittest or pytest test for add()"
        assert "prefers pytest over unittest" in user.blocks[1].text
        assert "prefers pytest" not in request.system  # system prompt stays frozen
        assert session_b.messages[0] == user  # persisted -> later requests keep the same prefix
        [ev] = [e for e in sink.events if isinstance(e, ContextInjected)]
        assert ev.source == "memory" and ev.item_ids == ("m001",) and ev.chars == len(user.blocks[1].text)

    async def test_failing_provider_is_reported_and_the_turn_continues(self):
        class Boom:
            source = "memory"

            async def provide(self, session, text):
                raise RuntimeError("db locked")

        sink = Sink()
        llm = FakeLLM([reply("ok")])
        loop = AgentLoop(llm, ToolRegistry(), events=sink, context_providers=[Boom()])
        session = Session()
        await loop.run_turn(session, "hi")
        assert session.messages[0].blocks == (TextBlock("hi"),)
        [ev] = [e for e in sink.events if isinstance(e, ContextInjected)]
        assert ev.error == "RuntimeError: db locked"
        assert any(isinstance(e, Notice) and "memory unavailable" in e.message for e in sink.events)

    async def test_context_span_in_trace_measures_provider_latency(self):
        clock = ManualClock()

        class Slow:
            source = "memory"

            async def provide(self, session, text):
                clock.advance(0.25)
                return InjectedContext("memory", "\n\n<memory>\n- [mem:abcd] fact: x\n</memory>", ("abcd",))

        tracer = Tracer(clock=clock)
        loop = AgentLoop(FakeLLM([reply("ok")], clock=clock), ToolRegistry(), events=tracer, clock=clock,
                         context_providers=[Slow()])
        session = Session()
        await loop.run_turn(session, "hi")
        [span] = [s for s in tracer.last_trace.spans if s.name == "context"]
        assert span.duration_ms == pytest.approx(250.0)
        assert span.attributes["item_ids"] == ["abcd"] and span.attributes["items"] == 1
        root = tracer.last_trace.spans[0]
        assert span.start_time == pytest.approx(root.start_time)

        stats = turn_stats(tracer.last_trace, {})
        assert (stats.context_ms, stats.context_items) == (pytest.approx(250.0), 1)
        assert stats.context_chars == len("\n\n<memory>\n- [mem:abcd] fact: x\n</memory>")

        timeline = build_timeline(tracer.last_trace, session.messages)
        assert timeline[0].details == ("hi",)  # the prompt, without the injected block
        [ctx] = [e for e in timeline if e.kind == "context"]
        assert ctx.title == "context memory -> 1 item(s)" and ctx.details[0] == "ids: abcd"

    async def test_cancellation_during_recall_still_finishes_the_turn(self):
        class Hang:
            source = "memory"

            async def provide(self, session, text):
                await asyncio.sleep(3600)

        sink = Sink()
        tracer = Tracer()
        loop = AgentLoop(FakeLLM([reply("never")]), ToolRegistry(), events=FanoutSink(sink, tracer),
                         context_providers=[Hang()])
        session = Session()
        task = asyncio.create_task(loop.run_turn(session, "hi"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        [done] = [e for e in sink.events if isinstance(e, TurnFinished)]
        assert done.outcome is TurnOutcome.CANCELLED
        assert tracer.last_trace is not None  # the turn's trace was still exported
        assert len(session) == 0  # nothing half-appended


class TestPhase3bService:
    async def test_privacy_rejects_and_redacts_on_every_write_path(self):
        svc = service()
        with pytest.raises(MemoryRejectedError) as e:
            await svc.remember("my password is hunter2")
        assert e.value.rules == ("password",)
        item = await svc.remember("call me at 13812345678")
        assert item.content == "call me at [cn_phone]"
        with pytest.raises(MemoryRejectedError):
            await svc.revise(item.id, "token: abc123")
        assert await svc.list() == [item]

    async def test_remember_tool_turns_a_rejection_into_an_error_result(self):
        out = await RememberTool(service()).run({"content": "api key is sk-abcdefghijklmnopqrstu"},
                                                ToolContext("c", "s"))
        assert out.is_error and "privacy rule" in out.content

    async def test_episode_ttl_is_configurable(self):
        clock = ManualClock()
        svc = service(clock=clock, episode_ttl_days=7)
        ep = await svc.remember("shipped v2", MemoryKind.EPISODE)
        fact = await svc.remember("uses uv")
        assert ep.expires_at == clock.wall() + 7 * DAY and fact.expires_at is None
        clock.advance(8 * DAY)
        assert [r.item.id for r in await svc.recall("shipped v2 uses uv")] == [fact.id]
        assert (await service(episode_ttl_days=None).remember("x", MemoryKind.EPISODE)).expires_at is None

    async def test_merge_memories_takes_max_importance_and_earliest_start(self):
        clock = ManualClock()
        svc = service(clock=clock)
        a = await svc.remember("prefers pytest", MemoryKind.PREFERENCE, importance=0.4, valid_from=clock.wall() - DAY)
        b = await svc.remember("prefers pytest for unit tests", MemoryKind.PREFERENCE, importance=0.9)
        closed, new = await svc.merge_memories([a.id, b.id], "prefers pytest for all tests")
        assert {c.id for c in closed} == {a.id, b.id}
        assert (new.importance, new.valid_from, new.provenance) == (0.9, a.valid_from, Provenance.MODEL)
        c = await svc.remember("uses docker")
        with pytest.raises(MemoryInvariantError):
            await svc.merge_memories([new.id, c.id], "x")  # different kinds
        with pytest.raises(MemoryNotFoundError):
            await svc.merge_memories([new.id, "missing"], "x")

    async def test_sweep_purges_history_and_restores_a_redacted_copy(self):
        store = InMemoryMemoryStore()
        lax = service(store, privacy=())
        old = await lax.remember("reach me at 13812345678")
        await lax.revise(old.id, "reach me at 13812345678 or a@b.com")
        await lax.remember("db password is hunter2")
        await lax.remember("uses Python 3.12")
        strict = service(store)
        strict._new_id = lambda: "fresh0000001"
        report = await strict.sweep_sensitive()
        assert (report.purged, report.rewritten) == (3, 1)
        assert sorted(m.content for m in await strict.list(include_inactive=True)) == [
            "reach me at [cn_phone] or [email]", "uses Python 3.12",
        ]


async def test_linear_fusion_option_and_system_note_variants():
    svc = service(fusion="linear", embedder=HashingEmbedding())
    await svc.remember("prefers pytest fixtures")
    await svc.remember("deploy with docker")
    assert [r.item.content for r in await svc.recall("pytest fixtures")][0] == "prefers pytest fixtures"
    assert "<memory>" in memory_system_note(False) and "recall" in memory_system_note(False)
    assert "recall" not in memory_system_note(True, tools=False)
    assert "<memory>" not in memory_system_note(False, inject=False)


class TestProfile:
    async def test_profile_injects_standing_preferences_once_per_session(self):
        svc = service()
        pref = await svc.remember("tests must use the stdlib unittest", MemoryKind.PREFERENCE, importance=0.9)
        proc = await svc.remember("run tests with bash scripts/check.sh", MemoryKind.PROCEDURE, importance=0.6)
        await svc.remember("lives in Suzhou")  # a fact: only by relevance
        await svc.remember("shipped v2", MemoryKind.EPISODE)
        provider = MemoryContextProvider(svc)
        session = Session()
        first = await provider.provide(session, "给 add 写一个单元测试")  # no keyword overlap at all
        assert first.item_ids == (pref.id, proc.id)
        session.append(Message("user", (TextBlock("x"), TextBlock(first.text))))
        assert await provider.provide(session, "再写一个") is None

    async def test_profile_limit_order_and_switch(self):
        svc = service(profile_k=2)
        low = await svc.remember("likes dark mode", MemoryKind.PREFERENCE, importance=0.3)
        high = await svc.remember("answers in English", MemoryKind.PREFERENCE, importance=0.9)
        mid = await svc.remember("two-space indent", MemoryKind.PREFERENCE, importance=0.6)
        assert [m.id for m in await svc.profile()] == [high.id, mid.id]
        assert [m.id for m in await svc.profile(exclude={high.id})] == [mid.id, low.id]
        assert await service(profile_k=0).profile() == []
