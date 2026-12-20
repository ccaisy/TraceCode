"""Terminal rendering of domain events + interactive approval."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import threading
from collections.abc import Callable
from typing import TextIO

from ...application.ports import ApprovalAnswer
from ...domain import (
    ApprovalRequested,
    CompactionStarted,
    ContextCompacted,
    ContextInjected,
    DomainEvent,
    ModelRetrying,
    Notice,
    ReasoningDelta,
    ReminderInjected,
    SubagentEvent,
    TextDelta,
    ToolCall,
    ToolCallDenied,
    ToolCallFinished,
    ToolCallStarted,
    ToolSpec,
    TurnFinished,
    TurnOutcome,
    TurnStarted,
)

DIM, RED, CYAN, YELLOW, RESET = "\x1b[2m", "\x1b[31m", "\x1b[36m", "\x1b[33m", "\x1b[0m"


class LineReader:
    """Reads terminal lines on a daemon thread.

    `input()` cannot be interrupted, so when a read is cancelled (Ctrl+C during an
    approval prompt cancels the turn) its thread stays blocked. The next read
    reuses that pending line instead of starting a second reader that would race
    it for stdin; daemon threads also never hold up interpreter exit."""

    def __init__(self, read: Callable[[str], str] | None = None, out: TextIO | None = None) -> None:
        self._read = read or (lambda prompt: input(prompt))  # looked up per call (tests patch it)
        self._out = out
        self._pending: asyncio.Future[str] | None = None

    async def readline(self, prompt: str) -> str:
        loop = asyncio.get_running_loop()
        fut = self._pending
        if fut is not None and fut.get_loop() is not loop:
            fut = None  # left over from an earlier event loop
        if fut is None:
            fut = self._start(loop, prompt)
        else:
            out = self._out or sys.stdout
            out.write(prompt)
            out.flush()
        self._pending = fut
        try:
            return await asyncio.shield(fut)
        finally:
            if fut.done():
                self._pending = None

    def _start(self, loop: asyncio.AbstractEventLoop, prompt: str) -> asyncio.Future[str]:
        fut: asyncio.Future[str] = loop.create_future()

        def deliver(line: str | None, error: BaseException | None) -> None:
            if fut.done():
                return
            if error is not None:
                fut.set_exception(error)
            else:
                fut.set_result(line or "")

        def work() -> None:
            try:
                line, error = self._read(prompt), None
            except BaseException as exc:  # EOFError, KeyboardInterrupt in the thread
                line, error = None, exc
            with contextlib.suppress(RuntimeError):  # the event loop is gone
                loop.call_soon_threadsafe(deliver, line, error)

        threading.Thread(target=work, name="tracecode-stdin", daemon=True).start()
        return fut


STDIN = LineReader()


def _summary(call: ToolCall, width: int = 100) -> str:
    args = json.dumps(dict(call.input), ensure_ascii=False)
    if len(args) > width:
        args = args[: width - 3] + "..."
    return f"{call.name}({args})"


class ConsoleEventSink:
    def __init__(self, out: TextIO | None = None) -> None:
        self.out = out or sys.stdout
        self._in_reasoning = False

    def _write(self, s: str) -> None:
        self.out.write(s)
        self.out.flush()

    def interrupted(self) -> None:
        """End whatever was being streamed (the turn was cancelled mid-output)."""
        self._write(f"{RESET}\n")
        self._in_reasoning = False

    def publish(self, event: DomainEvent) -> None:
        if isinstance(event, SubagentEvent):
            self._subagent(event)
            return
        match event:
            case ReasoningDelta(text=t):
                if not self._in_reasoning:
                    self._write(f"\n{DIM}[thinking] ")
                    self._in_reasoning = True
                self._write(t)
                return
            case _ if self._in_reasoning:
                self._write(f"{RESET}\n")
                self._in_reasoning = False
        match event:
            case TextDelta(text=t):
                self._write(t)
            case ToolCallStarted(call=c):
                self._write(f"\n{CYAN}> {_summary(c)}{RESET}\n")
            case ToolCallFinished(output=o):
                lines = o.content.splitlines() or [""]
                head = lines[0][:120]
                more = f" (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
                color = RED if o.is_error else DIM
                self._write(f"{color}  < {head}{more}{RESET}\n")
            case ToolCallDenied(call=c, reason=r):
                self._write(f"{YELLOW}  x {c.name}: {r}{RESET}\n")
            case ModelRetrying(attempt=a, max_retries=n, delay_s=d, error=err, partial_output=partial):
                dropped = " - the partial output above is discarded" if partial else ""
                self._write(f"\n{YELLOW}[model error: {err}; retry {a}/{n} in {d:.1f}s{dropped}]{RESET}\n")
            case ContextInjected(source=src, item_ids=ids) if ids:
                self._write(f"{DIM}[{src}: {len(ids)} recalled - {', '.join(ids)}]{RESET}\n")
            case CompactionStarted(reason=reason, tokens_before=tokens):
                self._write(f"\n{DIM}[compacting the conversation ({reason}, ~{tokens:,} tokens)...]{RESET}\n")
            case ContextCompacted(error=error) if error:
                self._write(f"{YELLOW}[compaction failed: {error}]{RESET}\n")
            case ContextCompacted() as e:
                self._write(
                    f"{DIM}[compacted: {e.summarized} message(s) folded into a {e.summary_chars:,}-char summary, "
                    f"{e.kept} kept; ~{e.tokens_before:,} -> ~{e.tokens_after:,} tokens; "
                    f"the next request rebuilds the prompt cache]{RESET}\n"
                )
            case ReminderInjected(source=source):
                self._write(f"{DIM}[reminder: {source}]{RESET}\n")
            case Notice(message=m):
                self._write(f"\n{YELLOW}{m}{RESET}\n")
            case TurnFinished(outcome=o, steps=s, usage=u, latency_ms=ms):
                tag = "" if o is TurnOutcome.DONE else f" {o.value}"
                cache = f" (cache read {u.cache_read_tokens}, write {u.cache_write_tokens})" if u.input_tokens else ""
                self._write(
                    f"\n{DIM}[{s} step(s), {ms / 1000:.1f}s, in {u.input_tokens}{cache} / "
                    f"out {u.output_tokens} tokens{tag}]{RESET}\n"
                )


    def _subagent(self, event: SubagentEvent) -> None:
        """One dim line per milestone of a sub-agent; its text and reasoning stay hidden
        (only its report, the spawn_agent result, matters to the main agent)."""
        path, inner = event.innermost()
        label = f"{DIM}  [{'/'.join(path)}]"
        match inner:
            case TurnStarted():
                line = f"{label} started{RESET}"
            case ToolCallStarted(call=c):
                line = f"{label} > {_summary(c, 90)}{RESET}"
            case ToolCallFinished(output=o) if o.is_error:
                line = f"{label}{RED} < {(o.content.splitlines() or [''])[0][:100]}{RESET}"
            case ToolCallDenied(call=c, reason=r):
                line = f"{label}{YELLOW} x {c.name}: {r}{RESET}"
            case ApprovalRequested(call=c):
                line = f"{label}{YELLOW} asks to run {c.name}{RESET}"
            case ModelRetrying(attempt=a, max_retries=n, error=err):
                line = f"{label}{YELLOW} model error: {err}; retry {a}/{n}{RESET}"
            case CompactionStarted():
                line = f"{label} compacting its context...{RESET}"
            case Notice(message=m):
                line = f"{label}{YELLOW} {m}{RESET}"
            case TurnFinished(outcome=o, steps=s, usage=u, latency_ms=ms):
                line = (f"{label} {o.value}: {s} step(s), {ms / 1000:.1f}s, "
                        f"in {u.input_tokens} / out {u.output_tokens} tokens{RESET}")
            case _:
                return
        if self._in_reasoning:
            self._write(f"{RESET}\n")
            self._in_reasoning = False
        self._write(line + "\n")


class ConsoleApproval:
    def __init__(self, reader: LineReader | None = None) -> None:
        self.reader = reader or STDIN

    async def ask(self, call: ToolCall, spec: ToolSpec) -> ApprovalAnswer:
        print(f"\n{YELLOW}Allow {spec.effect.value} tool?{RESET} {_summary(call, 400)}")
        while True:
            try:
                answer = (await self.reader.readline("  [y]es / [a]lways for this tool / [n]o: ")).strip().lower()
            except EOFError:  # no terminal to ask (e.g. `-p` with stdin closed): deny
                print("(no input available: denied)")
                return ApprovalAnswer.DENY
            if answer in ("y", "yes"):
                return ApprovalAnswer.ALLOW_ONCE
            if answer in ("a", "always"):
                return ApprovalAnswer.ALLOW_ALWAYS
            if answer in ("n", "no", ""):
                return ApprovalAnswer.DENY
