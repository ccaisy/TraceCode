"""The HTTP client (`tracecode.client`): SDK and terminal client against a real uvicorn server."""

from __future__ import annotations

import asyncio
import io
import json

import pytest
from conftest import serve
from test_http_api import ALICE, Env

from tracecode.adapters.coordination import LocalRateLimiter
from tracecode.adapters.llm.fake_llm import ManualClock, call_tools, reply
from tracecode.application.conversation import session_lock_key
from tracecode.client import (
    ApprovalRequest,
    AuthenticationError,
    ConflictError,
    NotFoundError,
    RateLimitedError,
    TraceCodeClient,
    TurnError,
)
from tracecode.client.cli import amain
from tracecode.domain import MemoryKind


def client_for(c, key="key-alice") -> TraceCodeClient:
    return TraceCodeClient(str(c.base_url), key, timeout_s=5)


class Script:
    """Reader that answers prompts from a list, then EOF (like Ctrl+D)."""

    def __init__(self, *lines: str) -> None:
        self.lines = list(lines)
        self.prompts: list[str] = []

    async def readline(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)


async def run_cli(c, *argv: str, reader=None, key="key-alice") -> tuple[int, str]:
    out = io.StringIO()
    code = await amain(["--url", str(c.base_url), "--api-key", key, *argv], out=out, reader=reader or Script(),
                       env={})
    return code, out.getvalue()


# --- SDK ----------------------------------------------------------------------------------------------------------

async def test_run_turn_collects_text_outcome_and_usage(tmp_path):
    env = Env(tmp_path, [reply("hello there")])
    async with serve(env.app) as c, client_for(c) as client:
        assert await client.health()
        sid = await client.create_session()
        result = await client.run_turn(sid, "hi")
        assert result.ok and result.text == "hello there" and result.outcome == "done"
        assert result.steps == 1 and result.usage["input_tokens"] == 10
        assert result.events[0].name == "session" and result.events[-1].name == "turn_finished"
        assert all(e.id for e in result.events[1:])  # every domain frame carries its sequence number
        [info] = await client.list_sessions()
        assert info.id == sid and info.message_count == 2 and info.title == "hi"
        messages = await client.get_session(sid)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert "raw" not in json.dumps(messages)


async def test_approval_callback_answers_and_the_tool_runs(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a.txt"})), reply("done")])
    asked: list[ApprovalRequest] = []

    async def approve(req):
        asked.append(req)
        assert [p.approval_id for p in await client.list_approvals()] == [req.approval_id]
        return "allow_once"

    async with serve(env.app) as c, client_for(c) as client:
        sid = await client.create_session()
        result = await client.run_turn(sid, "write it", on_approval=approve)
        assert result.ok and env.tool.calls == ["a.txt"]
        [req] = asked
        assert req.tool == "write" and req.input == {"x": "a.txt"} and req.effect == "destructive"
        assert req.session_id == sid and req.timeout_s == 5.0
        [call] = result.tool_calls
        assert call["event"] == "tool_call_finished" and call["output"]["content"] == "wrote a.txt"


async def test_without_a_callback_approvals_are_denied(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a"})), reply("ok, not written")])
    async with serve(env.app) as c, client_for(c) as client:
        result = await client.run_turn(await client.create_session(), "write")
        assert result.ok and env.tool.calls == []
        assert result.tool_calls[0]["event"] == "tool_call_denied"


async def test_errors_before_the_stream_are_typed(tmp_path):
    env = Env(tmp_path, [])
    async with serve(env.app) as c, client_for(c) as client:
        async with client_for(c, "wrong") as stranger:
            with pytest.raises(AuthenticationError):
                await stranger.create_session()
        with pytest.raises(NotFoundError):
            await client.run_turn("0" * 32, "hi")
        sid = await client.create_session()
        async with client_for(c, "key-bob") as bob:
            with pytest.raises(NotFoundError):  # another owner's session looks missing
                await bob.get_session(sid)
            with pytest.raises(NotFoundError):
                await bob.run_turn(sid, "hi")
        assert env.llm.requests == []


async def test_rate_limit_carries_retry_after(tmp_path):
    limiter = LocalRateLimiter(capacity=1, rate=0.25, clock=ManualClock())
    env = Env(tmp_path, [reply("one")], limiter=limiter)
    async with serve(env.app) as c, client_for(c) as client:
        sid = await client.create_session()
        await client.run_turn(sid, "one")
        with pytest.raises(RateLimitedError) as e:
            await client.run_turn(sid, "two")
        assert e.value.retry_after_s == 4 and e.value.status == 429


async def test_a_busy_session_is_a_conflict(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a"})), reply("done")])
    async with serve(env.app) as c, client_for(c) as client:
        sid = await client.create_session()

        async def while_waiting(req):
            with pytest.raises(ConflictError):
                await client.run_turn(sid, "again")
            return "deny"

        assert (await client.run_turn(sid, "first", on_approval=while_waiting)).ok


async def test_an_error_frame_raises_turn_error(tmp_path):
    env = Env(tmp_path, [])  # script exhausted: the fake model raises
    async with serve(env.app) as c, client_for(c) as client:
        sid = await client.create_session()
        with pytest.raises(TurnError) as e:
            await client.run_turn(sid, "hi")
        assert "exhausted" in e.value.message and e.value.result.outcome == "error"
        result = await client.run_turn(sid, "hi", raise_on_error=False)
        assert result.error is not None and not result.ok


async def test_leaving_the_stream_cancels_the_turn_on_the_server(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a"}))])
    async with serve(env.app) as c, client_for(c) as client:
        sid = await client.create_session()
        async for event in client.stream_turn(sid, "go"):
            if event.name == "approval_required":
                break
        key = session_lock_key(ALICE, sid)
        for _ in range(200):
            if not env.locks.held(key):
                break
            await asyncio.sleep(0.01)
        assert not env.locks.held(key) and env.tool.calls == []


async def test_memories_round_trip(tmp_path):
    env = Env(tmp_path, [])
    item = await env.memory(ALICE).remember("prefers pytest", MemoryKind.PREFERENCE)
    async with serve(env.app) as c, client_for(c) as client:
        assert [m["content"] for m in await client.list_memories()] == ["prefers pytest"]
        with pytest.raises(NotFoundError):
            await client.delete_memory("nope")
        assert await client.delete_memory(item.id) == 1
        assert await client.clear_memories() == 0


async def test_answer_must_be_known():
    async with TraceCodeClient("http://127.0.0.1:9", "k") as client:
        with pytest.raises(ValueError):
            await client.answer_approval("x", "maybe")  # type: ignore[arg-type]


# --- terminal client ----------------------------------------------------------------------------------------------

async def test_one_shot_prints_the_reply(tmp_path):
    env = Env(tmp_path, [reply("hello there")])
    async with serve(env.app) as c:
        code, out = await run_cli(c, "-p", "hi")
        assert code == 0
        assert "hello there" in out and "[1 step(s)" in out and "\x1b[" not in out  # no colors off a terminal


async def test_one_shot_json_and_auto_approve(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a"})), reply("written")])
    async with serve(env.app) as c:
        code, out = await run_cli(c, "-p", "write", "--json", "--approve", "allow")
        payload = json.loads(out)
        assert code == 0 and payload["ok"] and payload["text"] == "written"
        assert payload["tool_calls"] == [{"event": "tool_call_finished", "name": "write"}]
        assert env.tool.calls == ["a"]


async def test_repl_asks_for_approval_and_handles_commands(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a"})), reply("written"), reply("second")])
    reader = Script("write a", "y", "/history", "again", "/sessions", "/new", "/bogus", "/exit")
    async with serve(env.app) as c:
        code, out = await run_cli(c, reader=reader)
        assert code == 0 and env.tool.calls == ["a"]
        assert "Allow destructive tool? write" in out and "  [y]es" in reader.prompts[1]
        assert "> write" in out and "< wrote a" in out
        assert out.count("you> write a") == 1  # /history replays the first turn
        [sid] = [s["id"] for s in (await c.get("/sessions", headers={"X-API-Key": "key-alice"})).json()]
        assert f"* {sid}" in out  # /sessions marks the current one
        assert "unknown command /bogus" in out
        assert "resume with" not in out.split("/new")[-1]  # after /new there is no session to resume


async def test_resume_and_subcommands(tmp_path):
    env = Env(tmp_path, [reply("one"), reply("two")])
    await env.memory(ALICE).remember("prefers pytest", MemoryKind.PREFERENCE)
    async with serve(env.app) as c:
        code, out = await run_cli(c, "--json", "-p", "first")
        sid = json.loads(out)["session_id"]
        code, out = await run_cli(c, "-c", "--json", "-p", "second")
        assert code == 0 and json.loads(out)["session_id"] == sid  # -c continued the same session
        code, out = await run_cli(c, "show", sid)
        assert "you> first" in out and "two" in out
        code, out = await run_cli(c, "sessions")
        assert sid in out and "4 msg" in out
        code, out = await run_cli(c, "memories")
        assert "prefers pytest" in out
        code, out = await run_cli(c, "forget", "--all")
        assert "removed 1" in out
        code, _ = await run_cli(c, "-s", "0" * 32, "-p", "x")
        assert code == 2
        code, _ = await run_cli(c, "sessions", key="wrong")
        assert code == 2


def test_renderer_shows_subagent_progress():
    from tracecode.client import Event
    from tracecode.client.cli import Renderer, Style

    out = io.StringIO()
    r = Renderer(out, Style(False))
    base = {"agent": "worker-1", "role": "worker", "depth": 1, "call_id": "c1"}
    r.event(Event("subagent_event", {**base, "name": "turn_started", "event": {}}))
    r.event(Event("subagent_event", {**base, "name": "tool_call_started",
                                     "event": {"call": {"name": "shell", "input": {"command": "pytest"}}}}))
    r.event(Event("subagent_event", {**base, "name": "model_call_started", "event": {}}))
    r.event(Event("subagent_event", {**base, "name": "turn_finished", "event": {
        "outcome": "done", "steps": 3, "latency_ms": 2000, "usage": {"input_tokens": 10, "output_tokens": 2}}}))
    lines = out.getvalue().splitlines()
    assert lines[0].strip() == "[worker-1] started" and lines[1].strip().startswith("[worker-1] > shell(")
    assert lines[2].strip() == "[worker-1] done: 3 step(s), 2.0s, in 10 / out 2 tokens" and len(lines) == 3
