"""ConversationService: owner isolation, one turn per session, rate limits, lock loss."""

from __future__ import annotations

import asyncio

import pytest

from tracecode.adapters.coordination import LocalRateLimiter, LocalSessionLock
from tracecode.adapters.llm.fake_llm import FakeLLM, ManualClock, call_tools, reply
from tracecode.adapters.persistence import OwnerScopedSessionStore
from tracecode.application import (
    AgentLoop,
    ConversationService,
    RateLimitedError,
    SessionBusyError,
    SessionLockLostError,
    SessionNotFoundError,
    ToolRegistry,
)
from tracecode.application.conversation import session_lock_key
from tracecode.domain import Effect, InvalidIdentityError, Principal, ToolOutput, ToolSpec, TurnOutcome

ALICE = Principal("acme", "alice")
BOB = Principal("acme", "bob")
EVE = Principal("evil", "alice")  # same user id, other tenant


class Sink:
    def __init__(self):
        self.events = []

    def publish(self, event):
        self.events.append(event)


class GateTool:
    """A read-only tool that blocks until `gate` is set."""

    spec = ToolSpec("wait", "wait", {"type": "object", "properties": {}, "additionalProperties": False},
                    Effect.READ_ONLY)

    def __init__(self):
        self.gate = asyncio.Event()
        self.started = asyncio.Event()

    async def run(self, input, ctx):
        self.started.set()
        await self.gate.wait()
        return ToolOutput("done")


def make_service(tmp_path, script, *, tools=(), limiter=None):
    llm = FakeLLM(script)
    locks = LocalSessionLock()

    def agents(owner, session_id, events, approval):
        return AgentLoop(llm, ToolRegistry(list(tools)), events=events, approval=approval,
                         store=store.for_owner(owner))

    store = OwnerScopedSessionStore(tmp_path / "sessions")
    return ConversationService(store, agents, locks=locks, limiter=limiter), store, locks


class NoApproval:
    async def ask(self, call, spec):
        raise AssertionError("no approval expected")


async def test_turn_is_persisted_under_the_owner(tmp_path):
    service, store, locks = make_service(tmp_path, [reply("hi"), reply("again")])
    session = service.create_session(ALICE)
    assert [s.id for s in service.list_sessions(ALICE)] == [session.id]

    slot = await service.open_turn(ALICE, session.id)
    result = await slot.run("hello", Sink(), NoApproval())
    assert result.outcome is TurnOutcome.DONE
    assert not locks.held(session_lock_key(ALICE, session.id))
    assert (store.directory_for(ALICE) / f"{session.id}.jsonl").is_file()

    slot = await service.open_turn(ALICE, session.id)
    await slot.run("second", Sink(), NoApproval())
    _, messages = service.read_session(ALICE, session.id)
    assert [m.text for m in messages] == ["hello", "hi", "second", "again"]


@pytest.mark.parametrize("intruder", [BOB, EVE])
async def test_other_owners_cannot_see_or_continue_a_session(tmp_path, intruder):
    service, _, _ = make_service(tmp_path, [reply("hi")])
    session = service.create_session(ALICE)
    assert service.list_sessions(intruder) == []
    with pytest.raises(SessionNotFoundError):
        service.read_session(intruder, session.id)
    with pytest.raises(SessionNotFoundError):
        await service.open_turn(intruder, session.id)


async def test_session_ids_are_exact_and_validated(tmp_path):
    service, _, locks = make_service(tmp_path, [])
    session = service.create_session(ALICE)
    for bad in (session.id[:8], "../bob/x", "", "a" * 65):
        with pytest.raises(SessionNotFoundError):
            service.read_session(ALICE, bad)
        with pytest.raises(SessionNotFoundError):
            await service.open_turn(ALICE, bad)
    assert not locks._held  # failed opens never leave a lock behind


def test_principal_ids_are_validated():
    for tenant, user in (("a/b", "u"), ("t", ".."), ("", "u"), ("t", "x" * 65)):
        with pytest.raises(InvalidIdentityError):
            Principal(tenant, user)


async def test_second_turn_on_a_busy_session_is_rejected_and_history_stays_valid(tmp_path):
    gate = GateTool()
    service, store, _ = make_service(tmp_path, [call_tools(("wait", {})), reply("ok"), reply("next")], tools=[gate])
    session = service.create_session(ALICE)

    slot = await service.open_turn(ALICE, session.id)
    running = asyncio.create_task(slot.run("first", Sink(), NoApproval()))
    await gate.started.wait()
    with pytest.raises(SessionBusyError):
        await service.open_turn(ALICE, session.id)
    other = service.create_session(ALICE)  # other sessions of the same user are not blocked
    async with await service.open_turn(ALICE, other.id):
        pass
    gate.gate.set()
    assert (await running).outcome is TurnOutcome.DONE

    slot = await service.open_turn(ALICE, session.id)
    await slot.run("second", Sink(), NoApproval())
    reloaded = store.for_owner(ALICE).load(session.id)
    assert [m.role for m in reloaded.messages] == ["user", "assistant", "user", "assistant", "user", "assistant"]
    assert not reloaded.pending_tool_calls()


async def test_rate_limit_rejects_before_locking(tmp_path):
    clock = ManualClock()
    limiter = LocalRateLimiter(capacity=1, rate=0.5, clock=clock)
    service, _, locks = make_service(tmp_path, [reply("a")], limiter=limiter)
    session = service.create_session(ALICE)
    slot = await service.open_turn(ALICE, session.id)
    await slot.release()
    with pytest.raises(RateLimitedError) as err:
        await service.open_turn(ALICE, session.id)
    assert err.value.retry_after_s == pytest.approx(2.0)
    assert not locks._held
    await (await service.open_turn(BOB, service.create_session(BOB).id)).release()  # per user
    clock.advance(2.0)
    await (await service.open_turn(ALICE, session.id)).release()


async def test_losing_the_lock_cancels_the_turn_and_closes_pending_calls(tmp_path):
    gate = GateTool()
    service, store, locks = make_service(tmp_path, [call_tools(("wait", {}))], tools=[gate])
    session = service.create_session(ALICE)
    slot = await service.open_turn(ALICE, session.id)
    sink = Sink()
    running = asyncio.create_task(slot.run("go", sink, NoApproval()))
    await gate.started.wait()
    slot.lease.lost.set()
    with pytest.raises(SessionLockLostError):
        await running
    assert not locks.held(session_lock_key(ALICE, session.id))
    reloaded = store.for_owner(ALICE).load(session.id)
    assert reloaded.messages[-1].tool_results[0].is_error
    assert any(getattr(e, "outcome", None) is TurnOutcome.CANCELLED for e in sink.events)


async def test_cancelling_the_request_releases_the_lock(tmp_path):
    gate = GateTool()
    service, _, locks = make_service(tmp_path, [call_tools(("wait", {}))], tools=[gate])
    session = service.create_session(ALICE)
    slot = await service.open_turn(ALICE, session.id)
    running = asyncio.create_task(slot.run("go", Sink(), NoApproval()))
    await gate.started.wait()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert not locks.held(session_lock_key(ALICE, session.id))
