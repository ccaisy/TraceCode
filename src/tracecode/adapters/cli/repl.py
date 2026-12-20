from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Callable, Iterator

from ...application import (
    AgentLoop,
    LLMError,
    MemoryCurator,
    MemoryService,
    SessionNotFoundError,
    SessionRepositoryPort,
)
from ...domain import Session, latest_plan, plan_progress, render_plan
from .console import STDIN
from .memory_cmd import USAGE as MEMORY_USAGE
from .memory_cmd import handle_memory_command

HELP = (
    "/exit quit   /reset new session   /sessions list saved sessions   "
    "/resume <id> continue a saved session   /stats [-v] latency, tokens and cost of this session   "
    "/memory manage long-term memory (/memory help)   /context context window usage   "
    "/compact summarize older messages now   /plan current task plan   /help this help\n"
    "Ctrl+C cancels the running turn (the session keeps everything up to that point)."
)


def describe(session: Session) -> str:
    return f"session {session.id[:8]} ({len(session)} messages)"


def format_sessions(store: SessionRepositoryPort, current: Session | None = None, limit: int = 15) -> str:
    sessions = store.list_sessions(limit=limit)
    if not sessions:
        return "(no saved sessions)"
    rows = []
    for s in sessions:
        mark = "*" if current is not None and s.id == current.id else " "
        when = s.updated_at[:16].replace("T", " ")
        rows.append(f"{mark} {s.id[:8]}  {when}  {s.message_count:>4} msgs  {s.title or '(no prompt)'}")
    return "\n".join(rows)


def print_sessions(store: SessionRepositoryPort, current: Session | None = None) -> None:
    print(format_sessions(store, current))


def describe_plan(session: Session) -> str:
    state = latest_plan(session.messages)
    return ("(no plan in this session)" if state is None
            else f"plan ({plan_progress(state.plan)}):\n{render_plan(state.plan)}")


async def run_repl(
    loop: AgentLoop,
    banner: str,
    session: Session | None = None,
    store: SessionRepositoryPort | None = None,
    stats: Callable[[Session, bool], str] | None = None,
    memory: MemoryService | None = None,
    curator: MemoryCurator | None = None,
) -> None:
    try:
        await _repl(loop, banner, session, store, stats, memory, curator)
    finally:
        await loop.drain()  # let background memory updates finish before exiting


async def _repl(
    loop: AgentLoop,
    banner: str,
    session: Session | None,
    store: SessionRepositoryPort | None,
    stats: Callable[[Session, bool], str] | None,
    memory: MemoryService | None,
    curator: MemoryCurator | None,
) -> None:
    session = session or Session()
    print(banner)
    print(HELP)
    if len(session):
        print(f"(resumed {describe(session)})")
    while True:
        try:
            text = (await STDIN.readline("\n>>> ")).strip()
        except EOFError:
            return
        if not text:
            continue
        if text in ("/exit", "/quit"):
            return
        if text == "/help":
            print(HELP)
            continue
        if text in ("/stats", "/stats -v"):
            if stats is None:
                print("(tracing is disabled)")
            else:
                try:
                    print(stats(session, text.endswith("-v")))
                except (OSError, ValueError) as e:
                    print(f"(cannot read traces: {e})")
            continue
        if text == "/memory" or text.startswith("/memory "):
            if memory is None:
                print("(memory is disabled)")
                continue
            args = text.removeprefix("/memory").strip()
            if args in ("help", "-h", "--help"):
                print(MEMORY_USAGE)
                continue
            print(await handle_memory_command(memory, args, _confirm, curator))
            continue
        if text == "/context":
            print(describe_context(loop, session))
            continue
        if text == "/plan":
            print(describe_plan(session))
            continue
        if text == "/compact":
            if loop.compactor is None:
                print("(compaction is disabled)")
                continue
            if await loop.compact(session) is None:
                print("(nothing to compact)")
            continue
        if text == "/reset":
            session = Session()
            print("(new session)")
            continue
        if text == "/sessions" or text.startswith("/resume"):
            if store is None:
                print("(session storage is disabled)")
                continue
            if text == "/sessions":
                print_sessions(store, session)
                continue
            target = text.removeprefix("/resume").strip()
            if not target:
                print("usage: /resume <session id or prefix>   (see /sessions)")
                continue
            try:
                session = store.load(target)
            except (SessionNotFoundError, ValueError) as e:
                print(f"(cannot resume: {e})")
                continue
            print(f"(resumed {describe(session)})")
            continue
        await run_once(loop, session, text)


def describe_context(loop: AgentLoop, session: Session) -> str:
    cp = session.checkpoint
    estimate = loop.estimate_next_request(session)
    window = loop.context_window
    share = f" of {window:,} ({estimate / window:.0%})" if window else ""
    lines = [f"messages {len(session)}; next request ~{estimate:,} tokens{share}"]
    if cp is not None:
        lines.append(f"{len(session.checkpoints)} checkpoint(s); requests start with the summary of the first "
                     f"{cp.upto} messages ({len(cp.summary):,} chars, {cp.reason})")
    if loop.compactor is None:
        lines.append("automatic compaction is off")
    elif window:
        lines.append(f"automatic compaction at {loop.compactor.config.threshold:.0%} of the window")
    return "\n".join(lines)


async def _confirm(question: str) -> bool:
    try:
        answer = await STDIN.readline(question)
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


@contextlib.contextmanager
def cancel_on_sigint(task: asyncio.Task[object]) -> Iterator[None]:
    """While the turn runs, Ctrl+C cancels it instead of the whole program. The
    previous SIGINT handler (asyncio.run's) is put back afterwards."""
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


async def run_once(loop: AgentLoop, session: Session, text: str) -> bool:
    task = asyncio.ensure_future(loop.run_turn(session, text))
    with cancel_on_sigint(task):
        try:
            await task
            return True
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise  # we are being cancelled ourselves (e.g. the program is exiting)
            sink = loop.events
            for candidate in getattr(sink, "sinks", (sink,)):
                interrupted = getattr(candidate, "interrupted", None)
                if interrupted is not None:
                    interrupted()
            print("(turn cancelled - unfinished tool calls were closed; the session is saved)")
            return False
        except LLMError as e:
            print(f"\n[model error] {e}")
            return False
