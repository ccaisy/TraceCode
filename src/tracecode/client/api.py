"""Async Python SDK for the TraceCode HTTP service (phase 5).

Built on `httpx` (async HTTP, streaming) and `httpx-sse` (SSE frame parsing).
It speaks only the wire protocol of `adapters/http/app.py` and imports nothing
from the server side, so it can ship on its own.

    async with TraceCodeClient("http://127.0.0.1:8000", api_key="...") as client:
        sid = await client.create_session()
        async for event in client.stream_turn(sid, "list the files"):
            if event.name == "text_delta":
                print(event.data["text"], end="")
            elif event.name == "approval_required":
                await client.answer_approval(event.data["approval_id"], "allow_once")

or, collecting everything with an approval callback:

        result = await client.run_turn(sid, "fix the test", on_approval=lambda req: "deny")
        print(result.text, result.outcome)

Errors known before the turn starts (bad key, unknown session, a turn already
running, rate limit) raise `ApiError` subclasses before the first event. Once
the stream runs, the turn ends with a `turn_finished` event, or an `error` event
if the harness failed. Leaving the `stream_turn` iterator early (break,
cancellation, Ctrl+C) closes the connection, which cancels the turn on the server.
"""

from __future__ import annotations

import contextlib
import inspect
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from httpx_sse import aconnect_sse

ApprovalAnswer = Literal["allow_once", "allow_always", "deny"]
ANSWERS: tuple[ApprovalAnswer, ...] = ("allow_once", "allow_always", "deny")

DEFAULT_URL = "http://127.0.0.1:8000"


# --- errors -------------------------------------------------------------------------------------------------------

class ApiError(Exception):
    """A non-2xx response. `detail` is the server's message (FastAPI's `detail` field)."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


class AuthenticationError(ApiError):  # 401
    pass


class ForbiddenError(ApiError):  # 403
    pass


class NotFoundError(ApiError):  # 404: unknown, or another owner's (the server does not tell them apart)
    pass


class ConflictError(ApiError):  # 409: a turn of this session is already running / approval already answered
    pass


class RateLimitedError(ApiError):  # 429
    def __init__(self, status: int, detail: str, retry_after_s: float) -> None:
        super().__init__(status, detail)
        self.retry_after_s = retry_after_s


class TurnError(Exception):
    """The turn's stream ended with an `error` event (the harness failed, or the session lock was lost)."""

    def __init__(self, kind: str, message: str, result: TurnResult) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message
        self.result = result


_BY_STATUS: dict[int, type[ApiError]] = {401: AuthenticationError, 403: ForbiddenError, 404: NotFoundError,
                                         409: ConflictError}


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return response.text[:500] or response.reason_phrase
    detail = body.get("detail") if isinstance(body, dict) else body
    return detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)


def raise_for_status(response: httpx.Response) -> None:
    """Map an error response to an `ApiError` subclass (the body must already be read)."""
    if response.is_success:
        return
    status, detail = response.status_code, _detail(response)
    if status == 429:
        try:
            retry = float(response.headers.get("Retry-After", "1"))
        except ValueError:
            retry = 1.0
        raise RateLimitedError(status, detail, retry)
    raise _BY_STATUS.get(status, ApiError)(status, detail)


# --- wire data ----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Event:
    """One SSE frame of a turn: `name` is the snake_case domain event name (`text_delta`,
    `tool_call_started`, `turn_finished`, ...) or one of the service's own frames
    (`session`, `approval_required`, `approval_closed`, `error`); `data` is its JSON body."""

    name: str
    data: dict[str, Any]
    id: str | None = None


@dataclass(frozen=True)
class ApprovalRequest:
    """A tool call waiting for the owner's answer (from an `approval_required` frame or `GET /approvals`)."""

    approval_id: str
    session_id: str
    tool: str
    input: dict[str, Any]
    call_id: str = ""
    effect: str = ""
    timeout_s: float | None = None

    @classmethod
    def from_data(cls, data: dict[str, Any]) -> ApprovalRequest:
        call = data.get("call") or {}
        return cls(
            approval_id=data["approval_id"], session_id=data.get("session_id", ""), tool=call.get("name", "?"),
            input=dict(call.get("input") or {}), call_id=call.get("id", ""), effect=data.get("effect", ""),
            timeout_s=data.get("timeout_s"),
        )


@dataclass(frozen=True)
class SessionInfo:
    id: str
    created_at: str
    updated_at: str
    message_count: int
    title: str

    @classmethod
    def from_data(cls, data: dict[str, Any]) -> SessionInfo:
        return cls(data["id"], data.get("created_at", ""), data.get("updated_at", ""),
                   int(data.get("message_count", 0)), data.get("title", ""))


@dataclass(frozen=True)
class ServerInfo:
    """`GET /info`: where the caller's turns work. `workspace` is set only in local mode
    (in multi-user mode each user has a private directory whose server path is not shown);
    `shell` is host | docker | none."""

    mode: str
    workspace: str | None
    shell: str
    provider: str = ""
    model: str = ""
    user: str = ""
    tenant: str = ""

    @classmethod
    def from_data(cls, data: dict[str, Any]) -> ServerInfo:
        return cls(mode=data.get("mode", ""), workspace=data.get("workspace"), shell=data.get("shell", "none"),
                   provider=data.get("provider", ""), model=data.get("model", ""), user=data.get("user", ""),
                   tenant=data.get("tenant", ""))


@dataclass
class TurnResult:
    session_id: str
    text: str = ""  # the assistant's streamed text, all steps concatenated
    outcome: str | None = None  # TurnOutcome value ("done", "max_steps", ...); None if the stream broke off
    steps: int = 0
    usage: dict[str, int] = field(default_factory=dict)
    detail: str = ""
    latency_ms: float = 0.0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)  # tool_call_finished / _denied payloads
    events: list[Event] = field(default_factory=list)
    error: dict[str, Any] | None = None  # the `error` frame, if any

    @property
    def ok(self) -> bool:
        return self.error is None and self.outcome == "done"


ApprovalHandler = Callable[[ApprovalRequest], ApprovalAnswer | Awaitable[ApprovalAnswer]]
EventHandler = Callable[[Event], None | Awaitable[None]]


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


# --- client -------------------------------------------------------------------------------------------------------

class TraceCodeClient:
    """One API key = one principal (tenant, user). Every call is scoped to it by the server.

    `stream_read_timeout_s` bounds the silence on a turn stream; the server sends a
    keep-alive comment every 15 s by default, so it only fires if the server is gone."""

    def __init__(
        self, base_url: str = DEFAULT_URL, api_key: str | None = None, *, timeout_s: float = 30.0,
        stream_read_timeout_s: float = 90.0, transport: httpx.AsyncBaseTransport | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._owned = http is None
        self._http = http or httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout_s,
                                               transport=transport)
        if http is not None and api_key:
            self._http.headers.update(headers)
        self._stream_timeout = httpx.Timeout(timeout_s, read=stream_read_timeout_s)

    async def __aenter__(self) -> TraceCodeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owned:
            await self._http.aclose()

    @property
    def base_url(self) -> str:
        return str(self._http.base_url)

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        response = await self._http.request(method, path, **kwargs)
        raise_for_status(response)
        return response

    # sessions

    async def health(self) -> bool:
        try:
            return (await self._http.get("/healthz")).status_code == 200
        except httpx.HTTPError:
            return False

    async def server_info(self) -> ServerInfo:
        return ServerInfo.from_data((await self._request("GET", "/info")).json())

    async def create_session(self) -> str:
        return (await self._request("POST", "/sessions")).json()["id"]

    async def list_sessions(self, limit: int = 20) -> list[SessionInfo]:
        data = (await self._request("GET", "/sessions", params={"limit": limit})).json()
        return [SessionInfo.from_data(s) for s in data]

    async def get_session(self, session_id: str) -> list[dict[str, Any]]:
        """The session's messages: `{"role", "blocks": [{"type": "text" | "tool_call" | ...}], "origin"}`."""
        return (await self._request("GET", f"/sessions/{session_id}")).json()["messages"]

    # turns

    async def stream_turn(self, session_id: str, prompt: str) -> AsyncIterator[Event]:
        """Run one turn and yield its events as they arrive (keep-alive comments are skipped).

        Raises `ApiError` before the first event if the turn cannot start. Answer
        `approval_required` events with `answer_approval` while iterating."""
        async with aconnect_sse(self._http, "POST", f"/sessions/{session_id}/turns", json={"prompt": prompt},
                                timeout=self._stream_timeout) as source:
            response = source.response
            if not response.is_success:
                await response.aread()
                raise_for_status(response)
            async for sse in source.aiter_sse():
                try:
                    data = json.loads(sse.data) if sse.data else {}
                except json.JSONDecodeError:
                    data = {"raw": sse.data}
                yield Event(sse.event, data if isinstance(data, dict) else {"value": data}, sse.id or None)

    async def run_turn(
        self, session_id: str, prompt: str, *, on_event: EventHandler | None = None,
        on_approval: ApprovalHandler | None = None, raise_on_error: bool = True,
    ) -> TurnResult:
        """Run a turn to the end. `on_approval` answers each approval request (sync or
        async); without it every request is denied. Raises `TurnError` on an `error`
        frame unless `raise_on_error=False`."""
        result = TurnResult(session_id)
        async for event in self.stream_turn(session_id, prompt):
            result.events.append(event)
            if on_event is not None:
                await _maybe_await(on_event(event))
            d = event.data
            match event.name:
                case "text_delta":
                    result.text += d.get("text", "")
                case "tool_call_finished" | "tool_call_denied" | "tool_call_invalid":
                    result.tool_calls.append({"event": event.name, **d})
                case "approval_required":
                    request = ApprovalRequest.from_data(d)
                    answer = "deny" if on_approval is None else await _maybe_await(on_approval(request))
                    # timed out or answered elsewhere meanwhile: `approval_closed` tells which
                    with contextlib.suppress(NotFoundError, ConflictError):
                        await self.answer_approval(request.approval_id, answer)
                case "turn_finished":
                    result.outcome = d.get("outcome")
                    result.steps = int(d.get("steps", 0))
                    result.usage = dict(d.get("usage") or {})
                    result.detail = d.get("detail", "")
                    result.latency_ms = float(d.get("latency_ms", 0.0))
                case "error":
                    result.error = d
        if result.error is not None and raise_on_error:
            raise TurnError(str(result.error.get("type", "error")), str(result.error.get("message", "")), result)
        return result

    # approvals

    async def list_approvals(self) -> list[ApprovalRequest]:
        return [ApprovalRequest.from_data(a) for a in (await self._request("GET", "/approvals")).json()]

    async def answer_approval(self, approval_id: str, answer: ApprovalAnswer) -> None:
        if answer not in ANSWERS:
            raise ValueError(f"answer must be one of {ANSWERS}, got {answer!r}")
        await self._request("POST", f"/approvals/{approval_id}", json={"answer": answer})

    # memories (always the caller's own: the server maps `me` to the key's user)

    async def list_memories(self, include_inactive: bool = False) -> list[dict[str, Any]]:
        params = {"all": "true"} if include_inactive else None
        return (await self._request("GET", "/users/me/memories", params=params)).json()

    async def delete_memory(self, memory_id: str) -> int:
        """Physically delete a memory and its whole history; returns the number of rows removed."""
        return int((await self._request("DELETE", f"/users/me/memories/{memory_id}")).json()["removed"])

    async def clear_memories(self) -> int:
        return int((await self._request("DELETE", "/users/me/memories")).json()["removed"])
