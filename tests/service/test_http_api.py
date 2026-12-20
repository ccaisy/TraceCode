"""HTTP adapter end to end: auth, SSE turns, remote approval, isolation, 409 / 429, disconnects."""

from __future__ import annotations

import asyncio

import pytest
from conftest import serve, sse_events

from tracecode.adapters.coordination import LocalRateLimiter, LocalSessionLock
from tracecode.adapters.http import ApiKeyAuth, ApprovalBroker, HttpDeps, create_app
from tracecode.adapters.llm.fake_llm import FakeLLM, ManualClock, call_tools, reply
from tracecode.adapters.memory import InMemoryMemoryStore
from tracecode.adapters.persistence import OwnerScopedSessionStore
from tracecode.application import AgentLoop, ConversationService, MemoryService, SystemClock, ToolRegistry
from tracecode.application.conversation import session_lock_key
from tracecode.domain import Effect, MemoryKind, Principal, ToolOutput, ToolSpec

ALICE = Principal("acme", "alice")
BOB = Principal("acme", "bob")
A = {"Authorization": "Bearer key-alice"}
B = {"X-API-Key": "key-bob"}


class WriteTool:
    spec = ToolSpec("write", "write", {"type": "object", "properties": {"x": {"type": "string"}},
                                       "required": ["x"], "additionalProperties": False}, Effect.DESTRUCTIVE)

    def __init__(self):
        self.calls = []

    async def run(self, input, ctx):
        self.calls.append(input["x"])
        return ToolOutput(f"wrote {input['x']}")


class Env:
    def __init__(self, tmp_path, script, *, limiter=None, approval_timeout_s=5.0):
        self.llm = FakeLLM(script)
        self.tool = WriteTool()
        self.locks = LocalSessionLock()
        self.store = OwnerScopedSessionStore(tmp_path / "sessions")
        self.memory_store = InMemoryMemoryStore()
        self.memories: dict[Principal, MemoryService] = {}

        def agents(owner, session_id, events, approval):
            return AgentLoop(self.llm, ToolRegistry([self.tool]), events=events, approval=approval,
                             store=self.store.for_owner(owner))

        self.service = ConversationService(self.store, agents, locks=self.locks, limiter=limiter)
        self.broker = ApprovalBroker()
        self.app = create_app(HttpDeps(
            self.service, ApiKeyAuth.parse_spec("key-alice=acme:alice,key-bob=acme:bob"), self.broker,
            memories=self.memory, approval_timeout_s=approval_timeout_s, heartbeat_s=0.2,
        ))

    def memory(self, owner):
        if owner not in self.memories:
            self.memories[owner] = MemoryService(self.memory_store, user_id=owner.key, workspace_id=owner.user_id,
                                                 clock=SystemClock())
        return self.memories[owner]


async def collect(client, sid, prompt, headers=A, on=None):
    """Run a turn; `on(name, data)` may act on frames (e.g. answer an approval)."""
    seen = []
    async with client.stream("POST", f"/sessions/{sid}/turns", json={"prompt": prompt}, headers=headers) as r:
        assert r.status_code == 200, await r.aread()
        assert r.headers["content-type"].startswith("text/event-stream")
        async for name, data in sse_events(r):
            seen.append((name, data))
            if on is not None:
                await on(name, data)
    return seen


async def test_auth_is_required_except_for_health(tmp_path):
    env = Env(tmp_path, [])
    async with serve(env.app) as c:
        assert (await c.get("/healthz")).status_code == 200
        assert (await c.post("/sessions")).status_code == 401
        assert (await c.post("/sessions", headers={"Authorization": "Bearer nope"})).status_code == 401
        assert (await c.post("/sessions", headers=A)).status_code == 201


async def test_a_turn_streams_domain_events_and_is_saved(tmp_path):
    env = Env(tmp_path, [reply("hello there")])
    async with serve(env.app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        seen = await collect(c, sid, "hi")
        names = [n for n, _ in seen]
        assert names[0] == "session" and names[1] == "turn_started"
        assert ("text_delta", {"text": "hello there"}) in seen
        assert names[-1] == "turn_finished" and seen[-1][1]["outcome"] == "done"
        got = (await c.get(f"/sessions/{sid}", headers=A)).json()
        assert [m["role"] for m in got["messages"]] == ["user", "assistant"]
        assert "raw" not in str(got)
        assert [s["id"] for s in (await c.get("/sessions", headers=A)).json()] == [sid]


async def test_remote_approval_allows_the_call(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a.txt"})), reply("done")])
    async with serve(env.app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]

        async def answer(name, data):
            if name == "approval_required":
                assert data["call"]["name"] == "write" and data["effect"] == "destructive"
                assert [p["approval_id"] for p in (await c.get("/approvals", headers=A)).json()] == \
                    [data["approval_id"]]
                assert (await c.get("/approvals", headers=B)).json() == []
                url = f"/approvals/{data['approval_id']}"
                assert (await c.post(url, json={"answer": "allow_once"}, headers=B)).status_code == 404
                assert (await c.post(url, json={"answer": "maybe"}, headers=A)).status_code == 422
                assert (await c.post(url, json={"answer": "allow_once"}, headers=A)).status_code == 204

        seen = await collect(c, sid, "write it", on=answer)
        names = [n for n, _ in seen]
        assert "approval_requested" not in names  # replaced by approval_required with its id
        steps = ("approval_required", "approval_closed", "approval_resolved", "tool_call_started")
        order = [names.index(n) for n in steps]
        assert order == sorted(order)
        assert env.tool.calls == ["a.txt"]
        closed = dict(seen)["approval_closed"]
        assert closed["answer"] == "allow_once" and closed["reason"] == "answered"
        assert dict(seen)["approval_resolved"]["allowed"] is True
        late = await c.post(f"/approvals/{closed['approval_id']}", json={"answer": "deny"}, headers=A)
        assert late.status_code == 404


async def test_unanswered_approval_times_out_as_deny(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a"})), reply("ok, not written")], approval_timeout_s=0.3)
    async with serve(env.app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        seen = dict(await collect(c, sid, "write"))
        assert seen["approval_closed"]["reason"] == "timeout"
        assert seen["tool_call_denied"]["by"] == "user"
        assert seen["turn_finished"]["outcome"] == "done"
        assert env.tool.calls == []


async def test_sessions_are_isolated_between_owners(tmp_path):
    env = Env(tmp_path, [reply("x")])
    async with serve(env.app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        assert (await c.get(f"/sessions/{sid}", headers=B)).status_code == 404
        r = await c.post(f"/sessions/{sid}/turns", json={"prompt": "hi"}, headers=B)
        assert r.status_code == 404
        assert (await c.get("/sessions", headers=B)).json() == []
        assert (await c.get(f"/sessions/{sid[:8]}", headers=A)).status_code == 404  # exact ids only
        assert env.llm.requests == []


async def test_concurrent_turn_on_the_same_session_gets_409(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a"})), reply("done"), reply("second")])
    async with serve(env.app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]

        async def while_waiting(name, data):
            if name == "approval_required":
                second = await c.post(f"/sessions/{sid}/turns", json={"prompt": "again"}, headers=A)
                assert second.status_code == 409
                await c.post(f"/approvals/{data['approval_id']}", json={"answer": "deny"}, headers=A)

        await collect(c, sid, "first", on=while_waiting)
        seen = await collect(c, sid, "now")  # the lock is free again
        assert seen[-1][1]["outcome"] == "done"
        msgs = (await c.get(f"/sessions/{sid}", headers=A)).json()["messages"]
        assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant", "user", "assistant"]


async def test_rate_limit_answers_429_with_retry_after(tmp_path):
    limiter = LocalRateLimiter(capacity=1, rate=0.25, clock=ManualClock())
    env = Env(tmp_path, [reply("one")], limiter=limiter)
    async with serve(env.app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        await collect(c, sid, "one")
        r = await c.post(f"/sessions/{sid}/turns", json={"prompt": "two"}, headers=A)
        assert r.status_code == 429 and r.headers["retry-after"] == "4"


async def test_client_disconnect_cancels_the_turn_and_frees_the_session(tmp_path):
    env = Env(tmp_path, [call_tools(("write", {"x": "a"}))])
    async with serve(env.app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        async with c.stream("POST", f"/sessions/{sid}/turns", json={"prompt": "go"}, headers=A) as r:
            async for name, _ in sse_events(r):
                if name == "approval_required":
                    break  # leave while the turn waits for approval
        key = session_lock_key(ALICE, sid)
        for _ in range(200):
            if not env.locks.held(key):
                break
            await asyncio.sleep(0.01)
        assert not env.locks.held(key)
        assert env.broker.pending_for(ALICE) == []
        msgs = (await c.get(f"/sessions/{sid}", headers=A)).json()["messages"]
        result = msgs[-1]["blocks"][0]
        assert result["type"] == "tool_result" and result["is_error"] and "cancelled" in result["content"]
        assert env.tool.calls == []


async def test_harness_error_becomes_an_error_frame(tmp_path):
    env = Env(tmp_path, [])  # script exhausted -> the fake model raises
    async with serve(env.app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        seen = await collect(c, sid, "hi")
        assert seen[-1][0] == "error" and "exhausted" in seen[-1][1]["message"]
        assert not env.locks._held


async def test_memories_are_per_user(tmp_path):
    env = Env(tmp_path, [])
    mine = await env.memory(ALICE).remember("prefers pytest", MemoryKind.PREFERENCE)
    await env.memory(BOB).remember("likes tabs", MemoryKind.PREFERENCE)
    async with serve(env.app) as c:
        listed = (await c.get("/users/me/memories", headers=A)).json()
        assert [m["content"] for m in listed] == ["prefers pytest"]
        assert (await c.get("/users/alice/memories", headers=A)).status_code == 200
        assert (await c.get("/users/bob/memories", headers=A)).status_code == 403
        assert (await c.delete(f"/users/me/memories/{mine.id}", headers=B)).status_code == 404  # not Bob's
        assert (await c.delete(f"/users/me/memories/{mine.id}", headers=A)).json() == {"removed": 1}
        assert (await c.get("/users/me/memories", headers=A)).json() == []
        assert (await c.delete("/users/me/memories", headers=B)).json() == {"removed": 1}


@pytest.mark.parametrize("prompt", ["", "x" * 100_001])
async def test_prompt_is_validated(tmp_path, prompt):
    env = Env(tmp_path, [])
    async with serve(env.app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        r = await c.post(f"/sessions/{sid}/turns", json={"prompt": prompt}, headers=A)
        assert r.status_code == 422
        assert not env.locks._held


async def test_a_turn_cancelled_before_it_starts_still_releases_the_lock(tmp_path):
    from tracecode.adapters.http import app as app_module

    env = Env(tmp_path, [reply("never")])
    base = app_module.asyncio.BaseEventLoop
    original = base.create_task
    cancelled = []

    def cancel_first_turn(loop, coro, **kw):  # the client is gone before the turn task runs
        task = original(loop, coro, **kw)
        if not cancelled and getattr(coro, "__qualname__", "").endswith("run_turn.<locals>.run"):
            cancelled.append(task)
            task.cancel()
        return task

    async with serve(env.app) as c:
        sid = (await c.post("/sessions", headers=A)).json()["id"]
        base.create_task = cancel_first_turn
        try:
            async with c.stream("POST", f"/sessions/{sid}/turns", json={"prompt": "x"}, headers=A) as r:
                await r.aread()
        finally:
            base.create_task = original
        assert cancelled
        for _ in range(100):
            if not env.locks._held:
                break
            await asyncio.sleep(0.01)
        assert not env.locks._held
