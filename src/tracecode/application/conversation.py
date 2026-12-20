"""Serving conversations to many owners (phase 5).

`ConversationService` is what an inbound adapter (HTTP) calls. It adds what a
single-user CLI never needed, around the unchanged `AgentLoop.run_turn`:

1. every lookup goes through `SessionStorePort.for_owner(principal)`, so one
   owner can neither read nor continue another owner's session;
2. a per-user rate limit (token bucket) before any work;
3. a per-session lock: one turn at a time per session. A second request is
   rejected (`SessionBusyError`), never queued, so the session's append-only
   history never sees two writers;
4. if the lock is lost mid-turn (renewal failed / expired), the turn is
   cancelled: past that point another process may legitimately write.

Opening and running are split (`open_turn` -> `TurnSlot.run`) so the adapter can
answer 404 / 409 / 429 as plain HTTP errors before it starts a stream.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable

from ..domain import Notice, Principal, Session, TurnFinished
from .agent_loop import AgentLoop
from .ports import (
    ApprovalPort,
    EventSinkPort,
    LeasePort,
    OwnedSessionRepositoryPort,
    RateLimitedError,
    RateLimiterPort,
    SessionBusyError,
    SessionLockLostError,
    SessionLockPort,
    SessionNotFoundError,
    SessionStorePort,
    SessionSummary,
)

# Builds the loop for one turn of (owner, session id): tools confined to the
# owner's workspace, the owner's memory, the session's permission state ("always
# allow" answers outlive the turn), the turn's event sink and approval channel.
AgentFactory = Callable[[Principal, str, EventSinkPort, ApprovalPort], AgentLoop]

_SESSION_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def session_lock_key(owner: Principal, session_id: str) -> str:
    return f"session:{owner.tenant_id}:{owner.user_id}:{session_id}"


def rate_limit_key(owner: Principal) -> str:
    return f"user:{owner.tenant_id}:{owner.user_id}"


class ConversationService:
    def __init__(
        self,
        sessions: SessionStorePort,
        agents: AgentFactory,
        *,
        locks: SessionLockPort,
        limiter: RateLimiterPort | None = None,
    ) -> None:
        self.sessions = sessions
        self.agents = agents
        self.locks = locks
        self.limiter = limiter

    def repository(self, owner: Principal) -> OwnedSessionRepositoryPort:
        return self.sessions.for_owner(owner)

    def create_session(self, owner: Principal) -> Session:
        session = Session()
        self.repository(owner).create(session)
        return session

    def list_sessions(self, owner: Principal, limit: int = 20) -> list[SessionSummary]:
        return self.repository(owner).list_sessions(limit=limit)

    def read_session(self, owner: Principal, session_id: str) -> tuple[str, list]:
        _check_id(session_id)
        full_id, messages = self.repository(owner).read_messages(session_id)
        if full_id != session_id:  # the API takes exact ids only
            raise SessionNotFoundError(f"no session {session_id!r}")
        return full_id, messages

    async def open_turn(self, owner: Principal, session_id: str) -> TurnSlot:
        """Rate limit, lock, load. Raises RateLimitedError, SessionBusyError or
        SessionNotFoundError; on success the caller owns the slot and must
        `run` it or `release` it."""
        _check_id(session_id)
        if self.limiter is not None:
            decision = await self.limiter.take(rate_limit_key(owner))
            if not decision.allowed:
                raise RateLimitedError(decision.retry_after_s)
        # Lock the exact id before reading, so the history we load is the one we extend.
        lease = await self.locks.acquire(session_lock_key(owner, session_id))
        if lease is None:
            raise SessionBusyError(f"session {session_id} is already running a turn")
        try:
            repo = self.repository(owner)
            session = repo.load(session_id)
            if session.id != session_id:  # a prefix matched: the lock would be on the wrong key
                raise SessionNotFoundError(f"no session {session_id!r}")
        except BaseException:
            await lease.release()
            raise
        return TurnSlot(owner, session, lease, self.agents)


class TurnSlot:
    """A loaded session whose lock this request holds."""

    def __init__(self, owner: Principal, session: Session, lease: LeasePort, agents: AgentFactory) -> None:
        self.owner = owner
        self.session = session
        self.lease = lease
        self._agents = agents
        self._released = False

    async def run(self, prompt: str, events: EventSinkPort, approval: ApprovalPort) -> TurnFinished:
        """Run one turn, then release the lock. Cancelling this coroutine cancels the
        turn (the loop closes dangling tool calls and saves the session first)."""
        try:
            agent = self._agents(self.owner, self.session.id, events, approval)
            turn = asyncio.ensure_future(agent.run_turn(self.session, prompt))
            lost = asyncio.ensure_future(self.lease.lost.wait())
            try:
                await asyncio.wait({turn, lost}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                lost.cancel()
                if not turn.done():
                    turn.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await turn
            if turn.cancelled():
                events.publish(Notice("The session lock was lost mid-turn, so the turn was cancelled."))
                raise SessionLockLostError(f"lost the lock of session {self.session.id}")
            return turn.result()
        finally:
            await self.release()

    async def release(self) -> None:
        if not self._released:
            self._released = True
            await self.lease.release()

    async def __aenter__(self) -> TurnSlot:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.release()


def _check_id(session_id: str) -> None:
    if not _SESSION_ID.match(session_id):
        raise SessionNotFoundError(f"invalid session id: {session_id!r}")
