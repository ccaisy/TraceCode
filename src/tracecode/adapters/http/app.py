"""HTTP inbound adapter (phase 5a): FastAPI over `ConversationService`.

    POST   /sessions                       new session            -> 201 {"id"}
    GET    /sessions                       the caller's sessions
    GET    /sessions/{id}                  messages (vendor `raw` stripped)
    POST   /sessions/{id}/turns            {"prompt"} -> text/event-stream of domain events
    GET    /approvals                      the caller's approvals still waiting
    POST   /approvals/{id}                 {"answer": "allow_once" | "allow_always" | "deny"}
    GET    /users/{uid}/memories           ?all=true includes superseded / retracted
    DELETE /users/{uid}/memories/{mid}     physical delete of a memory and its history
    DELETE /users/{uid}/memories           all of the caller's memories
    GET    /info                           where the caller's turns work: mode, workspace, shell, model
    GET    /healthz

Every route except /healthz needs an API key; the principal it maps to scopes
every lookup. `{uid}` must be the caller's own user id (or `me`).

Turn errors that are known before anything runs are plain HTTP errors: 404
(unknown session, or another owner's), 409 (a turn of this session is already
running), 429 with Retry-After (rate limit). Once the stream has started, the
turn ends with a `turn_finished` frame, or an `error` frame if the harness
failed. If the client disconnects, the turn is cancelled: pending approvals are
dropped (the tool call becomes a "not executed" error result), the session is
saved and its lock released.
"""


import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ...application import (
    ApprovalAnswer,
    ConversationService,
    MemoryNotFoundError,
    MemoryService,
    RateLimitedError,
    SessionBusyError,
    SessionLockLostError,
    SessionNotFoundError,
)
from ...domain import Principal
from ..persistence.codec import encode_message
from ..wire import strip_raw
from .approval import ApprovalAlreadyAnsweredError, ApprovalBroker, ApprovalNotFoundError, HttpApproval
from .auth import ApiKeyAuth
from .sse import EventStream, frame, to_jsonable

MAX_PROMPT_CHARS = 100_000


@dataclass
class HttpDeps:
    service: ConversationService
    auth: ApiKeyAuth
    broker: ApprovalBroker
    memories: Callable[[Principal], MemoryService | None] | None = None
    info: Callable[[Principal], dict[str, Any]] | None = None
    approval_timeout_s: float = 300.0
    heartbeat_s: float = 15.0
    sse_coalesce_s: float = 0.0  # see EventStream
    on_shutdown: Callable[[], Awaitable[None]] | None = None


class TurnIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=MAX_PROMPT_CHARS)


class ApprovalIn(BaseModel):
    answer: ApprovalAnswer


def create_app(deps: HttpDeps) -> FastAPI:
    running: set[asyncio.Task[None]] = set()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        for task in list(running):
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        if deps.on_shutdown is not None:
            await deps.on_shutdown()

    app = FastAPI(title="TraceCode", version="0.5", lifespan=lifespan)
    service = deps.service

    def principal(
        authorization: Annotated[str | None, Header()] = None,
        x_api_key: Annotated[str | None, Header()] = None,
    ) -> Principal:
        found = deps.auth.authenticate(authorization, x_api_key)
        if found is None:
            raise HTTPException(401, "missing or invalid API key", headers={"WWW-Authenticate": "Bearer"})
        return found

    Caller = Annotated[Principal, Depends(principal)]

    def own_memories(uid: str, caller: Principal) -> MemoryService:
        if uid not in ("me", caller.user_id):
            raise HTTPException(403, "you can only access your own memories")
        memory = deps.memories(caller) if deps.memories is not None else None
        if memory is None:
            raise HTTPException(404, "memory is disabled on this server")
        return memory

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/info")
    async def info(caller: Caller) -> dict[str, Any]:
        found = deps.info(caller) if deps.info is not None else {}
        return {"user": caller.user_id, "tenant": caller.tenant_id, **found}

    @app.post("/sessions", status_code=201)
    async def create_session(caller: Caller) -> dict[str, str]:
        return {"id": service.create_session(caller).id}

    @app.get("/sessions")
    async def list_sessions(caller: Caller, limit: int = 20) -> list[dict[str, Any]]:
        return [to_jsonable(s) for s in service.list_sessions(caller, limit=max(1, min(limit, 100)))]

    @app.get("/sessions/{session_id}")
    async def get_session(session_id: str, caller: Caller) -> dict[str, Any]:
        try:
            sid, messages = service.read_session(caller, session_id)
        except SessionNotFoundError:
            raise HTTPException(404, "session not found") from None
        return {"id": sid, "messages": [strip_raw(encode_message(m)) for m in messages]}

    @app.post("/sessions/{session_id}/turns")
    async def run_turn(session_id: str, body: TurnIn, caller: Caller) -> StreamingResponse:
        try:
            slot = await service.open_turn(caller, session_id)
        except SessionNotFoundError:
            raise HTTPException(404, "session not found") from None
        except SessionBusyError:
            raise HTTPException(409, "a turn of this session is already running") from None
        except RateLimitedError as e:
            retry = max(1, int(e.retry_after_s + 0.999))
            raise HTTPException(429, str(e), headers={"Retry-After": str(retry)}) from None

        stream = EventStream(deps.heartbeat_s, deps.sse_coalesce_s)
        approval = HttpApproval(deps.broker, caller, session_id, stream, timeout_s=deps.approval_timeout_s)

        async def run() -> None:
            try:
                await slot.run(body.prompt, stream, approval)
            except SessionLockLostError as e:
                stream.send("error", {"type": "lock_lost", "message": str(e)})
            except asyncio.CancelledError:
                raise
            except Exception as e:  # the loop already closed pending calls and saved the session
                stream.send("error", {"type": type(e).__name__, "message": str(e)})
            finally:
                stream.close()

        loop = asyncio.get_running_loop()
        task = loop.create_task(run())
        running.add(task)

        def finished(t: asyncio.Task[None]) -> None:
            running.discard(t)
            # A task cancelled before its first step (client gone, server shutting
            # down) never runs `run()`'s finally nor `slot.run`'s: close the stream
            # and release the lock here too (both idempotent), or the response would
            # wait forever and the session would stay locked.
            stream.close()
            release = loop.create_task(slot.release())
            running.add(release)
            release.add_done_callback(running.discard)

        task.add_done_callback(finished)

        async def body_frames():
            try:
                yield frame("session", {"session_id": session_id})
                async for f in stream.frames():
                    yield f
            finally:
                # Client gone (or done): cancel the turn. Not awaited here - the
                # response's cancel scope would interrupt the wait; the task cleans
                # up on its own (closes pending calls, saves, releases the lock).
                if not task.done():
                    task.cancel()

        return StreamingResponse(body_frames(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/approvals")
    async def list_approvals(caller: Caller) -> list[dict[str, Any]]:
        return [{"approval_id": p.id, "session_id": p.session_id, "call": to_jsonable(p.call)}
                for p in deps.broker.pending_for(caller)]

    @app.post("/approvals/{approval_id}", status_code=204)
    async def answer_approval(approval_id: str, body: ApprovalIn, caller: Caller) -> Response:
        try:
            deps.broker.resolve(caller, approval_id, body.answer)
        except ApprovalNotFoundError:
            raise HTTPException(404, "approval not found (unknown, expired, or not yours)") from None
        except ApprovalAlreadyAnsweredError:
            raise HTTPException(409, "approval already answered") from None
        return Response(status_code=204)

    @app.get("/users/{uid}/memories")
    async def list_memories(uid: str, caller: Caller, all: bool = False) -> list[dict[str, Any]]:  # noqa: A002
        memory = own_memories(uid, caller)
        return [to_jsonable(m) for m in await memory.list(include_inactive=all)]

    @app.delete("/users/{uid}/memories/{memory_id}")
    async def delete_memory(uid: str, memory_id: str, caller: Caller) -> dict[str, int]:
        memory = own_memories(uid, caller)
        try:
            removed = await memory.purge(memory_id)
        except MemoryNotFoundError:
            removed = 0
        if not removed:
            raise HTTPException(404, "memory not found")
        return {"removed": removed}

    @app.delete("/users/{uid}/memories")
    async def delete_memories(uid: str, caller: Caller) -> dict[str, int]:
        memory = own_memories(uid, caller)
        return {"removed": await memory.purge_all()}

    return app
