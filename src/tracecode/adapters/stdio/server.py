"""Local stdio adapter: the agent as a child process of a terminal UI.

The TUI (`tui/`, Node) starts `python -m tracecode --stdio` and talks JSON lines,
one UTF-8 JSON object per line: commands on stdin, messages on stdout. No
network, no API key, no lock: one user, one process, one session at a time.

    client -> agent   {"id": 1, "op": "turn", "prompt": "..."}
                      {"id": 2, "op": "cancel"}                     the running turn / command
                      {"id": 3, "op": "answer", "approval_id": "...", "answer": "allow_once"|"allow_always"|"deny"}
                      {"id": 4, "op": "command", "text": "/context"}
                      {"id": 5, "op": "confirm", "confirm_id": "...", "yes": true}
    agent -> client   {"type": "ready", ...}                        first line: session, workspace, model, ...
                      {"type": "fatal", "error": {...}}             instead, when startup failed (bad config)
                      {"type": "event", "name": "...", "data": {}}  same frames as the HTTP service's SSE
                      {"type": "reply", "id": 1, "ok": true, "data": {...}}
                      {"type": "reply", "id": 1, "ok": false, "error": {"type": "...", "message": "..."}}

A turn's events arrive before its reply; the reply carries the outcome, or
`cancelled` / the model error. Approvals use the HTTP service's frames
(`approval_required` with a random approval id, then `approval_closed`); a
command that needs a yes/no (`/memory forget`) sends `confirm_required`. One
turn or command runs at a time; `cancel` stops it the way Ctrl+C does in the
REPL (dangling tool calls are closed, the session is saved). Stdin EOF ends the
process after the running work is cancelled and background upkeep drained.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, BinaryIO

from ...application import (
    AgentLoop,
    ApprovalAnswer,
    LLMError,
    MemoryCurator,
    MemoryService,
    SessionNotFoundError,
    SessionRepositoryPort,
)
from ...domain import DomainEvent, Session, ToolCall, ToolSpec
from ..cli.memory_cmd import USAGE as MEMORY_USAGE
from ..cli.memory_cmd import handle_memory_command
from ..cli.repl import HELP, describe_context, describe_plan, format_sessions
from ..persistence.codec import encode_message
from ..wire import event_frame, strip_raw, to_jsonable

PROTOCOL = 1


class LineWriter:
    """Writes one JSON object per line. Safe to call from any thread; a closed pipe
    (the UI went away) turns every later write into a no-op."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self.closed = False

    def send(self, message: dict[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            if self.closed:
                return
            try:
                self._stream.write(line.encode("utf-8"))
                self._stream.flush()
            except (BrokenPipeError, ValueError, OSError):
                self.closed = True

    def event(self, name: str, data: Any) -> None:
        self.send({"type": "event", "name": name, "data": data})


class StdioEventSink:
    """EventSinkPort: every forwarded domain event becomes one `event` line."""

    def __init__(self, out: LineWriter) -> None:
        self.out = out

    def publish(self, event: DomainEvent) -> None:
        frame = event_frame(event)
        if frame is not None:
            self.out.event(*frame)


class _Waiting:
    """Questions sent to the UI that wait for an answer, by random id."""

    def __init__(self) -> None:
        self._futures: dict[str, asyncio.Future[Any]] = {}

    def open(self) -> tuple[str, asyncio.Future[Any]]:
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        key = uuid.uuid4().hex
        self._futures[key] = future
        return key, future

    def close(self, key: str) -> None:
        future = self._futures.pop(key, None)
        if future is not None and not future.done():
            future.cancel()

    def resolve(self, key: str, value: Any) -> None:
        future = self._futures.get(key)
        if future is None or future.done():
            raise LookupError(key)
        future.set_result(value)


class StdioApproval:
    """ApprovalPort: asks the UI with an `approval_required` frame (same body as the
    HTTP service's) and waits for its `answer`. No timeout by default: the user is at
    this terminal; cancelling the turn drops the question (the call is not executed)."""

    def __init__(self, out: LineWriter, timeout_s: float | None = None) -> None:
        self.out = out
        self.timeout_s = timeout_s
        self._waiting = _Waiting()

    async def ask(self, call: ToolCall, spec: ToolSpec) -> ApprovalAnswer:
        key, future = self._waiting.open()
        self.out.event("approval_required", {
            "approval_id": key, "call": to_jsonable(call), "effect": spec.effect.value,
            "timeout_s": self.timeout_s, "answers": [a.value for a in ApprovalAnswer],
        })
        try:
            answer = await asyncio.wait_for(asyncio.shield(future), self.timeout_s)
            reason = "answered"
        except TimeoutError:
            answer, reason = ApprovalAnswer.DENY, "timeout"
        finally:
            self._waiting.close(key)
        self.out.event("approval_closed", {"approval_id": key, "answer": answer.value, "reason": reason})
        return answer

    def answer(self, approval_id: str, answer: ApprovalAnswer) -> None:
        self._waiting.resolve(approval_id, answer)


class RequestError(Exception):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass
class StdioOptions:
    info: dict[str, Any]  # static facts for the `ready` line: workspace, provider, model, ...
    stats: Callable[[Session, bool], str] | None = None


class StdioServer:
    """Runs turns and slash commands for one UI. `serve(lines)` returns at EOF."""

    def __init__(
        self,
        agent: AgentLoop,
        session: Session,
        out: LineWriter,
        approval: StdioApproval,
        options: StdioOptions,
        *,
        store: SessionRepositoryPort | None = None,
        memory: MemoryService | None = None,
        curator: MemoryCurator | None = None,
    ) -> None:
        self.agent = agent
        self.session = session
        self.out = out
        self.approval = approval
        self.options = options
        self.store = store
        self.memory = memory
        self.curator = curator
        self._job: asyncio.Task[None] | None = None
        self._confirms = _Waiting()

    # --- lifecycle --------------------------------------------------------------------------------------------------

    def commands(self) -> list[str]:
        names = ["help", "new", "context", "plan"]
        if self.store is not None:
            names += ["sessions", "resume"]
        if self.agent.compactor is not None:
            names.append("compact")
        if self.options.stats is not None:
            names.append("stats")
        if self.memory is not None:
            names.append("memory")
        return names

    def session_info(self) -> dict[str, Any]:
        return {"id": self.session.id, "messages": [strip_raw(encode_message(m)) for m in self.session.messages]}

    async def serve(self, lines: AsyncIterator[bytes | str]) -> None:
        self.out.send({"type": "ready", "protocol": PROTOCOL, **self.options.info,
                       "commands": self.commands(), "session": self.session_info()})
        try:
            async for line in lines:
                if line.strip():
                    self._dispatch(line)
        finally:
            job = self._job
            if job is not None and not job.done():
                job.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await job
            await self.agent.drain()

    def _dispatch(self, line: bytes | str) -> None:
        request_id: Any = None
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise RequestError("bad_request", "expected a JSON object")
            request_id = message.get("id")
            op = message.get("op")
            match op:
                case "turn":
                    prompt = message.get("prompt")
                    if not isinstance(prompt, str) or not prompt.strip():
                        raise RequestError("bad_request", "prompt must be a non-empty string")
                    self._start(request_id, self._turn(prompt))
                case "command":
                    text = message.get("text")
                    if not isinstance(text, str) or not text.startswith("/"):
                        raise RequestError("bad_request", "text must be a slash command")
                    self._start(request_id, self._command(text.strip()))
                case "cancel":
                    job = self._job
                    cancelled = job is not None and not job.done()
                    if cancelled:
                        job.cancel()
                    self._reply(request_id, {"cancelled": cancelled})
                case "answer":
                    try:
                        answer = ApprovalAnswer(message.get("answer"))
                    except ValueError:
                        raise RequestError("bad_request", f"unknown answer: {message.get('answer')!r}") from None
                    try:
                        self.approval.answer(str(message.get("approval_id")), answer)
                    except LookupError:
                        raise RequestError("not_found", "no such approval is waiting") from None
                    self._reply(request_id, {})
                case "confirm":
                    try:
                        self._confirms.resolve(str(message.get("confirm_id")), bool(message.get("yes")))
                    except LookupError:
                        raise RequestError("not_found", "no such question is waiting") from None
                    self._reply(request_id, {})
                case _:
                    raise RequestError("bad_request", f"unknown op: {op!r}")
        except json.JSONDecodeError as e:
            self._fail(None, "bad_request", f"invalid JSON: {e}")
        except RequestError as e:
            self._fail(request_id, e.kind, str(e))

    def _start(self, request_id: Any, work: Awaitable[dict[str, Any]]) -> None:
        if self._job is not None and not self._job.done():
            if asyncio.iscoroutine(work):
                work.close()
            raise RequestError("busy", "a turn or command is already running")

        async def run() -> None:
            try:
                self._reply(request_id, await work)
            except asyncio.CancelledError:
                self._fail(request_id, "cancelled", "cancelled; unfinished tool calls were closed")
            except RequestError as e:
                self._fail(request_id, e.kind, str(e))
            except LLMError as e:
                self._fail(request_id, "model_error", str(e))
            except Exception as e:  # the loop already closed pending calls and saved the session
                self._fail(request_id, type(e).__name__, str(e))

        self._job = asyncio.get_running_loop().create_task(run())

    def _reply(self, request_id: Any, data: dict[str, Any]) -> None:
        self.out.send({"type": "reply", "id": request_id, "ok": True, "data": data})

    def _fail(self, request_id: Any, kind: str, message: str) -> None:
        self.out.send({"type": "reply", "id": request_id, "ok": False, "error": {"type": kind, "message": message}})

    # --- work -------------------------------------------------------------------------------------------------------

    async def _turn(self, prompt: str) -> dict[str, Any]:
        finished = await self.agent.run_turn(self.session, prompt)
        return to_jsonable(finished)

    async def _confirm(self, question: str) -> bool:
        key, future = self._confirms.open()
        self.out.event("confirm_required", {"confirm_id": key, "question": question})
        try:
            return bool(await future)
        finally:
            self._confirms.close(key)

    async def _command(self, text: str) -> dict[str, Any]:
        """Slash commands of the REPL. The reply's `text` is shown as is; `session` is
        present when the current session changed (the UI redraws from its messages)."""
        name, _, args = text[1:].partition(" ")
        args = args.strip()
        if name not in self.commands() and name != "reset":
            raise RequestError("unknown_command", f"unknown command /{name} (see /help)")
        match name:
            case "help":
                return {"text": HELP}
            case "new" | "reset":
                self.session = Session()
                return {"text": "(new session)", "session": self.session_info()}
            case "context":
                return {"text": describe_context(self.agent, self.session)}
            case "plan":
                return {"text": describe_plan(self.session)}
            case "compact":
                result = await self.agent.compact(self.session)
                return {"text": "(nothing to compact)" if result is None else "(compacted)"}
            case "stats":
                assert self.options.stats is not None
                try:
                    return {"text": self.options.stats(self.session, args == "-v")}
                except (OSError, ValueError) as e:
                    return {"text": f"(cannot read traces: {e})"}
            case "memory":
                assert self.memory is not None
                if args in ("help", "-h", "--help"):
                    return {"text": MEMORY_USAGE}
                return {"text": await handle_memory_command(self.memory, args, self._confirm, self.curator)}
            case "sessions":
                assert self.store is not None
                return {"text": format_sessions(self.store, self.session)}
            case "resume":
                assert self.store is not None
                if not args:
                    usage = "usage: /resume <session id or prefix>\n"
                    return {"text": usage + format_sessions(self.store, self.session)}
                try:
                    self.session = self.store.load(args)
                except (SessionNotFoundError, ValueError) as e:
                    raise RequestError("not_found", f"cannot resume: {e}") from None
                return {"text": f"(resumed session {self.session.id[:8]}, {len(self.session)} messages)",
                        "session": self.session_info()}
        raise RequestError("unknown_command", f"unknown command /{name}")  # pragma: no cover


async def read_lines(stream: BinaryIO) -> AsyncIterator[bytes]:
    """Lines of a blocking stream, read on a daemon thread (works for pipes on every
    platform, unlike `connect_read_pipe`), until EOF."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    def pump() -> None:
        try:
            for line in iter(stream.readline, b""):
                loop.call_soon_threadsafe(queue.put_nowait, line)
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(RuntimeError):  # the event loop is already closed
                loop.call_soon_threadsafe(queue.put_nowait, None)

    threading.Thread(target=pump, name="stdio-reader", daemon=True).start()
    while (line := await queue.get()) is not None:
        yield line
