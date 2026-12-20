"""Chat state that outlives the page: one `ChatState` per (API key, session).

A turn runs as a task owned by its `ChatState`, not by the browser page, so a
reload or a closed tab does not cancel it (the HTTP stream to the server stays
open in this process). The page polls `state.transcript.version` and redraws;
opening the session again shows the same transcript, including approvals still
waiting. Stop cancels the task, which closes the stream, which cancels the turn
on the server. Two tabs of the same key on the same session share one state.

No NiceGUI here either: tests drive it with a real `TraceCodeClient`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
from collections.abc import Callable

from ..client import (
    ANSWERS,
    ApiError,
    ApprovalAnswer,
    ApprovalRequest,
    AuthenticationError,
    ConflictError,
    Event,
    NotFoundError,
    RateLimitedError,
    ServerInfo,
    SessionInfo,
    TraceCodeClient,
)
from .transcript import Transcript

ClientFactory = Callable[[str], TraceCodeClient]


class ChatState:
    def __init__(
        self, client: TraceCodeClient, session_id: str, *, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.session_id = session_id
        self.clock = clock
        self.transcript = Transcript()
        self.loaded = False
        self.task: asyncio.Task[None] | None = None
        self.turns_finished = 0  # the page refreshes the session list when this changes
        self.last_seen = clock()
        self._answers: dict[str, asyncio.Future[ApprovalAnswer]] = {}

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def seen(self) -> None:
        self.last_seen = self.clock()

    async def load(self, *, force: bool = False) -> None:
        """Replace the transcript with the stored history (not while a turn runs: the live one is newer)."""
        if self.running or (self.loaded and not force):
            return
        messages = await self.client.get_session(self.session_id)
        if not self.running:  # a turn may have started while we waited
            self.transcript = Transcript.from_history(messages)
            self.loaded = True

    def start(self, prompt: str) -> asyncio.Task[None]:
        if self.running:
            raise RuntimeError("a turn of this session is already running")
        self.transcript.user(prompt)
        self.task = asyncio.get_running_loop().create_task(self._turn(prompt), name=f"turn-{self.session_id}")
        return self.task

    def stop(self) -> None:
        if self.running:
            assert self.task is not None
            self.task.cancel()

    def answer(self, approval_id: str, answer: ApprovalAnswer) -> bool:
        """Answer a waiting approval; False if it is no longer waiting (timed out, answered in another tab)."""
        if answer not in ANSWERS:
            raise ValueError(f"answer must be one of {ANSWERS}, got {answer!r}")
        fut = self._answers.get(approval_id)
        if fut is None or fut.done():
            return False
        fut.set_result(answer)
        return True

    async def _on_event(self, event: Event) -> None:
        self.transcript.apply(event.name, event.data, now=self.clock())

    async def _on_approval(self, request: ApprovalRequest) -> ApprovalAnswer:
        fut: asyncio.Future[ApprovalAnswer] = asyncio.get_running_loop().create_future()
        self._answers[request.approval_id] = fut
        try:
            return await fut  # the server denies on its own timeout and sends approval_closed
        finally:
            self._answers.pop(request.approval_id, None)

    async def _turn(self, prompt: str) -> None:
        t = self.transcript
        try:
            await self.client.run_turn(self.session_id, prompt, on_event=self._on_event,
                                       on_approval=self._on_approval, raise_on_error=False)
        except asyncio.CancelledError:
            t.close_open_tools("unanswered", "turn stopped")
            t.note("warning", "已停止：服务端会关闭未完成的工具调用并保存会话")
            return
        except ConflictError:
            t.note("error", "该会话已有轮次在运行（另一个标签页或客户端），请稍后再试")
        except RateLimitedError as e:
            t.note("error", f"请求过于频繁，请 {e.retry_after_s:.0f} 秒后再试")
        except NotFoundError:
            t.note("error", "会话不存在")
        except AuthenticationError:
            t.note("error", "API key 无效，请重新登录")
        except ApiError as e:
            t.note("error", f"服务端错误 {e.status}: {e.detail}")
        except Exception as e:  # connection refused / dropped mid-stream
            t.note("error", f"与服务端的连接失败：{type(e).__name__}: {e}")
        finally:
            for fut in self._answers.values():
                fut.cancel()
            self._answers.clear()
            t.close_open_tools("unanswered", "stream ended")
            self.turns_finished += 1


def key_id(api_key: str) -> str:
    """Registry key for an API key (so the plain key is not spread around as a dict key)."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:32]


class Registry:
    """Process-wide: one client per API key, one `ChatState` per (key, session), browser logins.

    Logins map a browser id (NiceGUI's signed session cookie) to an API key, in memory
    only: restarting the web process logs everyone out, and no key is written to disk."""

    def __init__(self, base_url: str, *, default_key: str | None = None, idle_s: float = 1800.0,
                 client_factory: ClientFactory | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.base_url = base_url
        self.default_key = default_key
        self.idle_s = idle_s
        self.clock = clock
        self._factory = client_factory or (lambda key: TraceCodeClient(base_url, key))
        self._clients: dict[str, TraceCodeClient] = {}
        self._states: dict[tuple[str, str], ChatState] = {}
        self._logins: dict[str, str] = {}
        self._dark: dict[str, bool] = {}  # browser id -> chosen theme; absent = follow the system

    # --- logins ---------------------------------------------------------------------------------------------------

    def key_for(self, browser_id: str | None) -> str | None:
        if self.default_key:
            return self.default_key
        return self._logins.get(browser_id or "")

    async def login(self, browser_id: str, api_key: str) -> bool:
        """Check the key against the server (any authenticated call) and remember it for this browser."""
        api_key = api_key.strip()
        if not api_key:
            return False
        try:
            await self.client(api_key).list_sessions(limit=1)
        except AuthenticationError:
            return False
        self._logins[browser_id] = api_key
        return True

    def logout(self, browser_id: str) -> None:
        self._logins.pop(browser_id, None)

    # --- per-browser preferences (memory only, like logins) ------------------------------------------------------

    def dark_for(self, browser_id: str | None) -> bool | None:
        """The theme this browser chose (True = dark), or None to follow the system. Every page
        applies it, so it survives navigation (a new chat moves to its session page) and reloads."""
        return self._dark.get(browser_id or "")

    def set_dark(self, browser_id: str, dark: bool) -> None:
        if browser_id:
            self._dark[browser_id] = dark

    # --- clients and states ---------------------------------------------------------------------------------------

    def client(self, api_key: str) -> TraceCodeClient:
        kid = key_id(api_key)
        if kid not in self._clients:
            self._clients[kid] = self._factory(api_key)
        return self._clients[kid]

    def state(self, api_key: str, session_id: str) -> ChatState:
        self.sweep()
        k = (key_id(api_key), session_id)
        if k not in self._states:
            self._states[k] = ChatState(self.client(api_key), session_id, clock=self.clock)
        state = self._states[k]
        state.seen()
        return state

    async def info(self, api_key: str) -> ServerInfo:
        """Workspace and shell mode, asked once per page load (cheap; the server may restart in between)."""
        return await self.client(api_key).server_info()

    async def sessions(self, api_key: str, limit: int = 50) -> list[SessionInfo]:
        return await self.client(api_key).list_sessions(limit=limit)

    def running(self, api_key: str) -> set[str]:
        kid = key_id(api_key)
        return {sid for (k, sid), s in self._states.items() if k == kid and s.running}

    def sweep(self) -> None:
        """Forget states no page has looked at for `idle_s` and that run no turn."""
        cutoff = self.clock() - self.idle_s
        for k, s in list(self._states.items()):
            if not s.running and s.last_seen < cutoff:
                del self._states[k]

    async def close(self) -> None:
        tasks = [s.task for s in self._states.values() if s.task is not None and not s.task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for c in self._clients.values():
            with contextlib.suppress(Exception):
                await c.aclose()
        self._clients.clear()
        self._states.clear()
