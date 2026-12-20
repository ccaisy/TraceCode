"""Web UI turn state (`tracecode.web.state`, no NiceGUI) against a real uvicorn server."""

from __future__ import annotations

import asyncio

import pytest
from conftest import serve
from test_http_api import ALICE, Env

from tracecode.adapters.llm.fake_llm import call_tools, reply
from tracecode.application.conversation import session_lock_key
from tracecode.client import TraceCodeClient
from tracecode.web.state import Registry
from tracecode.web.transcript import AssistantText, Note, ToolCard, TurnSummary


async def until(cond, timeout_s=5.0):
    for _ in range(int(timeout_s / 0.01)):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met in time")


def registry_for(c, **kw) -> Registry:
    url = str(c.base_url)
    return Registry(url, client_factory=lambda key: TraceCodeClient(url, key, timeout_s=5), **kw)


# --- state ----------------------------------------------------------------------------------------------------------

async def test_turn_streams_into_the_transcript_and_history_reloads(tmp_path):
    env = Env(tmp_path, [reply("hello there")])
    async with serve(env.app) as c:
        reg = registry_for(c)
        sid = await reg.client("key-alice").create_session()
        state = reg.state("key-alice", sid)
        await state.load()
        await state.start("hi")
        kinds = [type(i) for i in state.transcript.items]
        assert kinds[1:] == [AssistantText, TurnSummary] and state.transcript.items[1].text == "hello there"
        assert not state.running and state.turns_finished == 1
        again = reg.state("key-alice", sid)
        assert again is state  # same key + session = same state (a reload attaches to it)
        await state.load(force=True)
        assert [i.text for i in state.transcript.items] == ["hi", "hello there"]
        await reg.close()


async def test_approval_answered_through_the_state(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a.txt"})), reply("done")])
    async with serve(env.app) as c:
        reg = registry_for(c)
        sid = await reg.client("key-alice").create_session()
        state = reg.state("key-alice", sid)
        state.loaded = True
        task = state.start("write it")
        await until(lambda: state.transcript.pending_approvals())
        [card] = state.transcript.pending_approvals()
        assert card.approval.effect == "destructive" and card.approval.deadline is not None
        assert not state.answer("unknown", "deny")
        assert state.answer(card.approval.approval_id, "allow_once")
        await task
        assert env.tool.calls == ["a.txt"] and card.status == "ok" and card.output == "wrote a.txt"
        await reg.close()


async def test_stop_cancels_the_turn_on_the_server(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a"}))])
    async with serve(env.app) as c:
        reg = registry_for(c)
        sid = await reg.client("key-alice").create_session()
        state = reg.state("key-alice", sid)
        state.loaded = True
        task = state.start("go")
        await until(lambda: state.transcript.pending_approvals())
        assert reg.running("key-alice") == {sid}
        state.stop()
        await task
        [card] = [i for i in state.transcript.items if isinstance(i, ToolCard)]
        assert card.status == "unanswered" and "已停止" in state.transcript.items[-1].text
        await until(lambda: not env.locks.held(session_lock_key(ALICE, sid)))
        assert env.tool.calls == [] and reg.running("key-alice") == set()
        await reg.close()


async def test_a_busy_session_becomes_a_note(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a"})), reply("done")])
    async with serve(env.app) as c:
        reg = registry_for(c)
        sid = await reg.client("key-alice").create_session()
        first = reg.state("key-alice", sid)
        first.loaded = True
        task = first.start("one")
        await until(lambda: first.transcript.pending_approvals())
        async with TraceCodeClient(str(c.base_url), "key-alice", timeout_s=5) as other:  # another client, same session
            from tracecode.client import ConflictError
            with pytest.raises(ConflictError):
                await other.run_turn(sid, "two")
            # the same turn started through a second web process: a note, not a crash
            second = registry_for(c).state("key-alice", sid)
            second.loaded = True
            await second.start("two")
            note = second.transcript.items[-1]
            assert isinstance(note, Note) and note.level == "error" and "已有轮次在运行" in note.text
            await second.client.aclose()
        first.stop()
        await task
        await reg.close()


async def test_login_checks_the_key_and_idle_states_are_swept(tmp_path):
    env = Env(tmp_path, [])
    now = [0.0]
    async with serve(env.app) as c:
        reg = registry_for(c, idle_s=60, clock=lambda: now[0])
        assert not await reg.login("b1", "wrong") and reg.key_for("b1") is None
        assert not await reg.login("b1", "  ")
        assert await reg.login("b1", " key-alice ") and reg.key_for("b1") == "key-alice"
        assert reg.key_for("b2") is None  # per browser
        s = reg.state("key-alice", "x" * 32)
        now[0] = 50
        assert reg.state("key-alice", "x" * 32) is s  # looking at it refreshes it
        now[0] = 100
        reg.sweep()
        assert reg.state("key-alice", "x" * 32) is s  # idle for 50 s < 60 s
        now[0] = 200
        reg.sweep()
        assert reg.state("key-alice", "x" * 32) is not s
        reg.logout("b1")
        assert reg.key_for("b1") is None
        assert Registry("http://x", default_key="k").key_for(None) == "k"
        await reg.close()
