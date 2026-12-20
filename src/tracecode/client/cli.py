"""Terminal client for the TraceCode HTTP service.

    tracecode-client                         interactive chat in a new session
    tracecode-client -s SESSION_ID           resume a session (-c: the most recent one)
    tracecode-client -p "prompt" [--json]    one turn, then exit (exit code 1 if the turn did not finish)
    tracecode-client sessions | show ID | memories [--all] | forget ID | forget --all | approvals

Server and key come from --url / TRACECODE_URL (default http://127.0.0.1:8000) and
--api-key / TRACECODE_API_KEY (the plain key; the server's TRACECODE_API_KEYS maps it
to a tenant:user). Tool approvals are asked in the terminal (--approve ask), or
answered automatically with --approve allow | deny; with no terminal to ask, deny.
Ctrl+C during a turn closes the stream, which cancels the turn on the server.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from typing import Any, Protocol, TextIO

import httpx

from .api import (
    DEFAULT_URL,
    ApiError,
    ApprovalAnswer,
    ApprovalRequest,
    ConflictError,
    Event,
    NotFoundError,
    RateLimitedError,
    TraceCodeClient,
    TurnResult,
)

HELP = """commands:
  /new               start a new session (created at the next prompt)
  /sessions          list your sessions
  /resume ID         switch to a session
  /history           show the current session's messages
  /approvals         approvals still waiting (e.g. from another terminal)
  /memories [all]    your long-term memories (all = with superseded / retracted)
  /forget ID         delete a memory and its history
  /exit              quit (also Ctrl+D)"""


# --- terminal helpers ---------------------------------------------------------------------------------------------

class Style:
    def __init__(self, enabled: bool) -> None:
        self.dim, self.red, self.cyan, self.yellow, self.bold, self.reset = (
            ("\x1b[2m", "\x1b[31m", "\x1b[36m", "\x1b[33m", "\x1b[1m", "\x1b[0m") if enabled else ("",) * 6)


class Reader(Protocol):
    async def readline(self, prompt: str) -> str: ...


class LineReader:
    """`input()` on a daemon thread. A read abandoned by cancellation (Ctrl+C at an
    approval prompt) keeps its thread blocked; the next read reuses that pending line
    instead of starting a second thread that would race it for stdin."""

    def __init__(self, out: TextIO | None = None) -> None:
        self._out = out
        self._pending: asyncio.Future[str] | None = None

    async def readline(self, prompt: str) -> str:
        loop = asyncio.get_running_loop()
        fut = self._pending if self._pending is not None and self._pending.get_loop() is loop else None
        if fut is None:
            fut = self._pending = self._start(loop, prompt)
        else:
            out = self._out or sys.stdout
            out.write(prompt)
            out.flush()
        try:
            return await asyncio.shield(fut)
        finally:
            if fut.done():
                self._pending = None

    @staticmethod
    def _start(loop: asyncio.AbstractEventLoop, prompt: str) -> asyncio.Future[str]:
        fut: asyncio.Future[str] = loop.create_future()

        def deliver(line: str | None, error: BaseException | None) -> None:
            if not fut.done():
                fut.set_exception(error) if error is not None else fut.set_result(line or "")

        def work() -> None:
            try:
                line, error = input(prompt), None
            except BaseException as exc:  # EOFError, KeyboardInterrupt in the thread
                line, error = None, exc
            with contextlib.suppress(RuntimeError):  # the event loop is gone
                loop.call_soon_threadsafe(deliver, line, error)

        threading.Thread(target=work, name="tracecode-client-stdin", daemon=True).start()
        return fut


@contextlib.contextmanager
def cancel_on_sigint(task: asyncio.Task[Any]) -> Iterator[None]:
    """While a turn runs, Ctrl+C cancels it instead of the whole program."""
    loop = asyncio.get_running_loop()
    try:
        previous = signal.getsignal(signal.SIGINT)
        loop.add_signal_handler(signal.SIGINT, task.cancel)
    except (NotImplementedError, RuntimeError, ValueError):  # Windows, or not the main thread
        yield
        return
    try:
        yield
    finally:
        loop.remove_signal_handler(signal.SIGINT)
        if previous is not None:
            signal.signal(signal.SIGINT, previous)


def _call_summary(name: str, args: Any, width: int = 100) -> str:
    text = json.dumps(args, ensure_ascii=False)
    return f"{name}({text if len(text) <= width else text[: width - 3] + '...'})"


def _first_line(text: str, width: int = 120) -> str:
    lines = text.splitlines() or [""]
    more = f" (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
    return lines[0][:width] + more


# --- rendering ----------------------------------------------------------------------------------------------------

class Renderer:
    """Streams turn events to the terminal (the client-side twin of the CLI's ConsoleEventSink)."""

    def __init__(self, out: TextIO, style: Style) -> None:
        self.out, self.s = out, style
        self._in_reasoning = False
        self._at_line_start = True

    def write(self, text: str) -> None:
        if text:
            self.out.write(text)
            self.out.flush()
            self._at_line_start = text.endswith("\n")

    def line(self, text: str) -> None:
        """Write `text` on a line of its own."""
        self.write(("" if self._at_line_start else "\n") + text + "\n")

    def after_input(self) -> None:
        """The user answered a prompt: the terminal echoed the line and its newline."""
        self._at_line_start = True

    def end_stream(self) -> None:
        if self._in_reasoning:
            self.write(self.s.reset)
            self._in_reasoning = False
        if not self._at_line_start:
            self.write("\n")

    def event(self, e: Event) -> None:
        s, d = self.s, e.data
        if e.name == "reasoning_delta":
            if not self._in_reasoning:
                self.line(f"{s.dim}[thinking]")
                self.write(s.dim)
                self._in_reasoning = True
            self.write(d.get("text", ""))
            return
        if self._in_reasoning:
            self.write(s.reset)
            self._in_reasoning = False
            self.line("")
        call = d.get("call") or {}
        match e.name:
            case "text_delta":
                self.write(d.get("text", ""))
            case "tool_call_started":
                self.line(f"{s.cyan}> {_call_summary(call.get('name', '?'), call.get('input'))}{s.reset}")
            case "tool_call_finished":
                out = d.get("output") or {}
                color = s.red if out.get("is_error") else s.dim
                self.line(f"{color}  < {_first_line(out.get('content', ''))}{s.reset}")
            case "tool_call_denied":
                self.line(f"{s.yellow}  x {call.get('name', '?')}: {d.get('reason', '')}{s.reset}")
            case "tool_call_invalid":
                self.line(f"{s.yellow}  x {d.get('name', '?')}: {d.get('error', '')}{s.reset}")
            case "approval_closed" if d.get("reason") == "timeout":
                self.line(f"{s.yellow}[approval timed out: denied]{s.reset}")
            case "model_retrying":
                dropped = " - the partial output above is discarded" if d.get("partial_output") else ""
                self.line(f"{s.yellow}[model error: {d.get('error')}; retry {d.get('attempt')}/"
                          f"{d.get('max_retries')} in {d.get('delay_s', 0):.1f}s{dropped}]{s.reset}")
            case "context_injected" if d.get("item_ids"):
                ids = d["item_ids"]
                self.line(f"{s.dim}[{d.get('source')}: {len(ids)} recalled - {', '.join(ids)}]{s.reset}")
            case "compaction_started":
                self.line(f"{s.dim}[compacting the conversation ({d.get('reason')}, "
                          f"~{d.get('tokens_before', 0):,} tokens)...]{s.reset}")
            case "context_compacted" if d.get("error"):
                self.line(f"{s.yellow}[compaction failed: {d['error']}]{s.reset}")
            case "context_compacted":
                self.line(f"{s.dim}[compacted: {d.get('summarized')} message(s) summarized, {d.get('kept')} kept; "
                          f"~{d.get('tokens_before', 0):,} -> ~{d.get('tokens_after', 0):,} tokens]{s.reset}")
            case "reminder_injected":
                self.line(f"{s.dim}[reminder: {d.get('source')}]{s.reset}")
            case "subagent_event":
                self.subagent(d)
            case "notice":
                self.line(f"{s.yellow}{d.get('message', '')}{s.reset}")
            case "error":
                self.line(f"{s.red}[server error: {d.get('type')}: {d.get('message')}]{s.reset}")
            case "turn_finished":
                u = d.get("usage") or {}
                outcome = d.get("outcome")
                tag = "" if outcome == "done" else f" {outcome}"
                cache = (f" (cache read {u.get('cache_read_tokens', 0)}, write {u.get('cache_write_tokens', 0)})"
                         if u.get("input_tokens") else "")
                detail = f": {d['detail']}" if d.get("detail") and outcome != "done" else ""
                self.line(f"{s.dim}[{d.get('steps', 0)} step(s), {d.get('latency_ms', 0) / 1000:.1f}s, "
                          f"in {u.get('input_tokens', 0)}{cache} / out {u.get('output_tokens', 0)} tokens"
                          f"{tag}{detail}]{s.reset}")

    def subagent(self, d: dict[str, Any]) -> None:
        """One dim line per sub-agent milestone (phase 6)."""
        s, inner, name = self.s, d.get("event") or {}, d.get("name")
        label = f"{s.dim}  [{d.get('agent', '?')}]"
        call = inner.get("call") or {}
        match name:
            case "turn_started":
                self.line(f"{label} started{s.reset}")
            case "tool_call_started":
                self.line(f"{label} > {_call_summary(call.get('name', '?'), call.get('input'))}{s.reset}")
            case "tool_call_finished" if (inner.get("output") or {}).get("is_error"):
                self.line(f"{label}{s.red} < {_first_line(inner['output'].get('content', ''))}{s.reset}")
            case "tool_call_denied":
                self.line(f"{label}{s.yellow} x {call.get('name', '?')}: {inner.get('reason', '')}{s.reset}")
            case "notice":
                self.line(f"{label}{s.yellow} {inner.get('message', '')}{s.reset}")
            case "turn_finished":
                u = inner.get("usage") or {}
                self.line(f"{label} {inner.get('outcome')}: {inner.get('steps', 0)} step(s), "
                          f"{inner.get('latency_ms', 0) / 1000:.1f}s, in {u.get('input_tokens', 0)} / "
                          f"out {u.get('output_tokens', 0)} tokens{s.reset}")

    def history(self, messages: list[dict[str, Any]]) -> None:
        s = self.s
        results: dict[str, Any] = {}
        for m in messages:
            for b in m.get("blocks", []):
                if b.get("type") == "tool_result":
                    results[b.get("call_id")] = b
        for m in messages:
            role = m.get("role")
            for b in m.get("blocks", []):
                kind = b.get("type")
                if kind == "text":
                    text = b.get("text", "")
                    if role == "user" and text.lstrip().startswith("<"):  # injected memory / reminders
                        self.line(f"{s.dim}  {_first_line(text.strip(), 100)}{s.reset}")
                    elif role == "user":
                        self.line(f"{s.bold}you>{s.reset} {text}")
                    else:
                        self.line(text)
                elif kind == "reasoning" and b.get("text"):
                    self.line(f"{s.dim}[thinking] {_first_line(b['text'], 100)}{s.reset}")
                elif kind == "tool_call":
                    self.line(f"{s.cyan}> {_call_summary(b.get('name', '?'), b.get('input'))}{s.reset}")
                    r = results.get(b.get("id"))
                    if r is not None:
                        color = s.red if r.get("is_error") else s.dim
                        self.line(f"{color}  < {_first_line(r.get('content', ''))}{s.reset}")


# --- approvals ----------------------------------------------------------------------------------------------------

class Approver:
    """Answers `approval_required` frames: asks in the terminal, or a fixed answer."""

    def __init__(self, mode: str, reader: Reader, renderer: Renderer) -> None:
        self.mode, self.reader, self.r = mode, reader, renderer

    async def __call__(self, req: ApprovalRequest) -> ApprovalAnswer:
        s = self.r.s
        if self.mode in ("allow", "deny"):
            answer: ApprovalAnswer = "allow_once" if self.mode == "allow" else "deny"
            self.r.line(f"{s.yellow}[{answer}: {_call_summary(req.tool, req.input)}]{s.reset}")
            return answer
        timeout = f", {req.timeout_s:.0f}s to answer" if req.timeout_s else ""
        self.r.line(f"{s.yellow}Allow {req.effect or 'this'} tool?{s.reset} {_call_summary(req.tool, req.input, 400)}"
                    f"{s.dim}{timeout}{s.reset}")
        while True:
            try:
                text = (await self.reader.readline("  [y]es / [a]lways for this tool / [n]o: ")).strip().lower()
            except EOFError:
                self.r.line("(no input available: denied)")
                return "deny"
            self.r.after_input()
            if text in ("y", "yes"):
                return "allow_once"
            if text in ("a", "always"):
                return "allow_always"
            if text in ("n", "no", ""):
                return "deny"


# --- the session ------------------------------------------------------------------------------------------------

class ClientApp:
    def __init__(self, client: TraceCodeClient, out: TextIO, reader: Reader, *, approve: str = "ask",
                 color: bool = False, info: TextIO | None = None) -> None:
        """`out` gets results; `info` (default: `out`) gets the rendering and status lines, so
        `--json` can send them to stderr and keep stdout parseable."""
        self.client, self.out, self.reader = client, out, reader
        self.r = Renderer(info or out, Style(color))
        self.approver = Approver(approve, reader, self.r)
        self.session_id: str | None = None

    def say(self, text: str = "") -> None:
        self.r.line(text)

    async def turn(self, prompt: str, *, render: bool = True) -> TurnResult | None:
        """Run one turn in the current session (created first if needed). None if it could not start
        or was cancelled."""
        if self.session_id is None:
            self.session_id = await self.client.create_session()
            if render:
                self.say(f"{self.r.s.dim}[session {self.session_id}]{self.r.s.reset}")
        events = self.r.event if render else None
        work = asyncio.ensure_future(self.client.run_turn(
            self.session_id, prompt, on_event=events, on_approval=self.approver, raise_on_error=False))
        with cancel_on_sigint(work):
            try:
                result = await work
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
                self.r.end_stream()
                self.say("(turn cancelled - the server closes unfinished tool calls and saves the session)")
                return None
            except RateLimitedError as e:
                self.say(f"rate limited: try again in {e.retry_after_s:.0f}s")
                return None
            except ConflictError:
                self.say("a turn of this session is already running (another terminal?)")
                return None
            finally:
                self.r.end_stream()
        return result

    async def resume(self, session_id: str) -> bool:
        try:
            messages = await self.client.get_session(session_id)
        except NotFoundError:
            self.say(f"no session {session_id!r}")
            return False
        self.session_id = session_id
        self.say(f"{self.r.s.dim}[session {session_id}, {len(messages)} message(s); /history to show them]"
                 f"{self.r.s.reset}")
        return True

    async def show_sessions(self, limit: int = 20) -> None:
        sessions = await self.client.list_sessions(limit)
        if not sessions:
            self.say("(no sessions)")
        for info in sessions:
            mark = "*" if info.id == self.session_id else " "
            self.say(f"{mark} {info.id}  {info.updated_at[:19].replace('T', ' ')}  {info.message_count:>4} msg  "
                     f"{info.title}")

    async def show_history(self, session_id: str) -> None:
        self.r.history(await self.client.get_session(session_id))

    async def show_approvals(self) -> None:
        pending = await self.client.list_approvals()
        if not pending:
            self.say("(no approvals waiting)")
        for a in pending:
            self.say(f"{a.approval_id}  session {a.session_id}  {_call_summary(a.tool, a.input)}")

    async def show_memories(self, include_inactive: bool = False) -> None:
        items = await self.client.list_memories(include_inactive)
        if not items:
            self.say("(no memories)")
        for m in items:
            status = "" if m.get("status") == "active" else f" [{m.get('status')}]"
            scope = f" @{m['workspace_id']}" if m.get("workspace_id") else ""
            self.say(f"{m.get('id')}  {m.get('kind', ''):<10} {m.get('content', '')}{scope}"
                     f"{self.r.s.dim}{status}{self.r.s.reset}")

    async def forget(self, memory_id: str | None) -> None:
        if memory_id is None:
            self.say(f"removed {await self.client.clear_memories()} row(s)")
            return
        try:
            self.say(f"removed {await self.client.delete_memory(memory_id)} row(s)")
        except NotFoundError:
            self.say(f"no memory {memory_id!r}")

    async def command(self, line: str) -> bool:
        """Handle a slash command; False means quit."""
        name, _, arg = line[1:].strip().partition(" ")
        arg = arg.strip()
        match name:
            case "exit" | "quit" | "q":
                return False
            case "help" | "?":
                self.say(HELP)
            case "new":
                self.session_id = None
                self.say("(a new session starts with the next prompt)")
            case "sessions":
                await self.show_sessions()
            case "resume" if arg:
                await self.resume(arg)
            case "history" if self.session_id:
                await self.show_history(self.session_id)
            case "history":
                self.say("(no session yet)")
            case "approvals":
                await self.show_approvals()
            case "memories":
                await self.show_memories(include_inactive=arg == "all")
            case "forget" if arg:
                await self.forget(arg)
            case _:
                self.say(f"unknown command /{name} {arg}".rstrip() + " - /help lists them")
        return True

    async def repl(self) -> None:
        s = self.r.s
        self.say(f"{s.dim}TraceCode client - {self.client.base_url}; /help for commands, Ctrl+D to quit{s.reset}")
        while True:
            try:
                line = (await self.reader.readline(f"{s.bold}you>{s.reset} ")).strip()
            except EOFError:
                self.say()
                break
            if not line:
                continue
            try:
                if line.startswith("/"):
                    if not await self.command(line):
                        break
                else:
                    await self.turn(line)
            except ApiError as e:
                self.say(f"{s.red}{e}{s.reset}")
            except httpx.HTTPError as e:
                self.say(f"{s.red}connection error: {type(e).__name__}: {e}{s.reset}")
        if self.session_id:
            self.say(f"{s.dim}resume with: tracecode-client -s {self.session_id}{s.reset}")


# --- entry point --------------------------------------------------------------------------------------------------

def build_parser(env: dict[str, str]) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tracecode-client", description="Client for the TraceCode HTTP service",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=HELP)
    p.add_argument("--url", default=env.get("TRACECODE_URL", DEFAULT_URL), help="server URL (env TRACECODE_URL)")
    p.add_argument("--api-key", default=env.get("TRACECODE_API_KEY"), help="API key (env TRACECODE_API_KEY)")
    p.add_argument("-s", "--session", help="resume this session id")
    p.add_argument("-c", "--continue", dest="cont", action="store_true", help="resume the most recent session")
    p.add_argument("-p", "--prompt", help="run one turn and exit")
    p.add_argument("--json", action="store_true", help="with -p: print the result as JSON instead of streaming")
    p.add_argument("--approve", choices=("ask", "allow", "deny"), default="ask",
                   help="how to answer tool approvals (default: ask in the terminal)")
    p.add_argument("--no-color", action="store_true")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")
    sessions = sub.add_parser("sessions", help="list your sessions")
    sessions.add_argument("--limit", type=int, default=20)
    show = sub.add_parser("show", help="print a session's messages")
    show.add_argument("session_id")
    memories = sub.add_parser("memories", help="list your memories")
    memories.add_argument("--all", action="store_true", help="include superseded / retracted ones")
    forget = sub.add_parser("forget", help="delete a memory (and its history), or --all")
    target = forget.add_mutually_exclusive_group(required=True)
    target.add_argument("memory_id", nargs="?")
    target.add_argument("--all", action="store_true")
    sub.add_parser("approvals", help="approvals still waiting for an answer")
    return p


async def amain(argv: Sequence[str] | None = None, *, out: TextIO | None = None, reader: Reader | None = None,
                env: dict[str, str] | None = None,
                client_factory: Callable[[str, str], TraceCodeClient] | None = None) -> int:
    env = dict(os.environ) if env is None else env
    out = out or sys.stdout
    args = build_parser(env).parse_args(argv)
    if not args.api_key:
        print("no API key: pass --api-key or set TRACECODE_API_KEY", file=sys.stderr)
        return 2
    color = not args.no_color and "NO_COLOR" not in env and out.isatty() and not args.json
    factory = client_factory or (lambda url, key: TraceCodeClient(url, key))
    async with factory(args.url, args.api_key) as client:
        info = sys.stderr if args.json else out
        app = ClientApp(client, out, reader or LineReader(info), approve=args.approve, color=color, info=info)
        try:
            return await _dispatch(app, args)
        except ApiError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        except httpx.HTTPError as e:
            print(f"cannot reach {args.url}: {type(e).__name__}: {e}", file=sys.stderr)
            return 2


async def _dispatch(app: ClientApp, args: argparse.Namespace) -> int:
    match args.command:
        case "sessions":
            await app.show_sessions(args.limit)
            return 0
        case "show":
            await app.show_history(args.session_id)
            return 0
        case "memories":
            await app.show_memories(args.all)
            return 0
        case "forget":
            await app.forget(None if args.all else args.memory_id)
            return 0
        case "approvals":
            await app.show_approvals()
            return 0
    if args.session and not await app.resume(args.session):
        return 2
    if args.cont and not args.session:
        recent = await app.client.list_sessions(1)
        if recent:
            await app.resume(recent[0].id)
    if args.prompt is None:
        await app.repl()
        return 0
    result = await app.turn(args.prompt, render=not args.json)
    if args.json:
        payload = {"session_id": app.session_id, "ok": bool(result and result.ok)}
        if result is not None:
            payload |= {"text": result.text, "outcome": result.outcome, "steps": result.steps,
                        "usage": result.usage, "detail": result.detail, "error": result.error,
                        "tool_calls": [{"event": t["event"], "name": (t.get("call") or {}).get("name", t.get("name"))}
                                       for t in result.tool_calls]}
        app.out.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return 0 if result is not None and result.ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    if sys.stdin.isatty():
        with contextlib.suppress(ImportError):
            import readline  # noqa: F401  (line editing and history for input())
    try:
        return asyncio.run(amain(argv))
    except KeyboardInterrupt:
        print()
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
