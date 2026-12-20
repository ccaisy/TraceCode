"""Command-line entry points behind scripts/trace_report.py and scripts/replay.py.

Like bootstrap, this module wires concrete adapters together, so it may import
any of them.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .adapters.cli import format_report, format_timeline
from .adapters.observability import JsonlTraceStore, read_trace_file
from .adapters.persistence import JsonlSessionRepository, session_dir_for
from .application import SessionNotFoundError, Trace, build_timeline, build_upkeep_timeline, split_traces, summarize
from .bootstrap import Config, load_dotenv, load_prices


def _base_parser(prog: str, description: str) -> argparse.ArgumentParser:
    env = os.environ
    p = argparse.ArgumentParser(prog=prog, description=description)
    p.add_argument("--home", type=Path, default=Path(env["TRACECODE_HOME"]) if env.get("TRACECODE_HOME") else None,
                   help="TraceCode home (default: $TRACECODE_HOME or ~/.tracecode)")
    p.add_argument("--workspace", type=Path, default=Path(env.get("TRACECODE_WORKSPACE", ".")),
                   help="workspace whose traces to read (default: current directory)")
    p.add_argument("--trace-dir", type=Path, help="read traces from this directory (overrides --home/--workspace)")
    return p


def _trace_dir(args: argparse.Namespace, cfg: Config) -> Path:
    return args.trace_dir or cfg.trace_dir


def _config(args: argparse.Namespace) -> Config:
    return Config(workspace=args.workspace, **({"home": args.home} if args.home else {}))


def _resolve_session(store: JsonlTraceStore, prefix: str | None) -> str:
    ids = store.session_ids()
    if not ids:
        raise SessionNotFoundError(f"no traces under {store.directory}")
    if prefix is None:
        return ids[0]
    matches = [i for i in ids if i.startswith(prefix)]
    if not matches:
        raise SessionNotFoundError(f"no traced session matches {prefix!r}")
    if len(matches) > 1:
        raise SessionNotFoundError(f"{prefix!r} is ambiguous ({len(matches)} sessions match)")
    return matches[0]


def report_main(argv: list[str] | None = None) -> int:
    load_dotenv()
    p = _base_parser("trace_report", "Summarize latency, tokens, cache and cost from TraceCode traces.")
    p.add_argument("files", nargs="*", type=Path, help="trace files to read instead of the workspace's traces")
    p.add_argument("--session", help="only this session (id or prefix)")
    p.add_argument("--last", type=int, help="only the N most recent sessions")
    p.add_argument("--steps", action="store_true", help="show every model call")
    args = p.parse_args(argv)
    cfg = _config(args)
    try:
        prices = load_prices(cfg.settings_files)
        traces: list[Trace] = []
        if args.files:
            for path in args.files:
                traces += read_trace_file(path)
        else:
            store = JsonlTraceStore(_trace_dir(args, cfg))
            if args.session:
                ids = [_resolve_session(store, args.session)]
            else:
                ids = store.session_ids()
                if args.last:
                    ids = ids[: args.last]
            for sid in ids:
                traces += store.load(sid)
    except (OSError, ValueError, SessionNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(format_report(summarize(traces, prices), per_step=args.steps))
    return 0


def replay_main(argv: list[str] | None = None) -> int:
    load_dotenv()
    p = _base_parser("replay", "Rebuild the timeline of one turn from its trace and session files.")
    p.add_argument("session", nargs="?", help="session id or prefix (default: most recently traced)")
    p.add_argument("--turn", type=int, default=-1, help="turn number, 1-based; negative counts from the end")
    p.add_argument("--list", action="store_true", help="list the session's turns instead")
    p.add_argument("--width", type=int, default=160, help="clip message text to this many characters")
    p.add_argument("--session-dir", type=Path, help="read sessions from this directory (overrides --home/--workspace)")
    args = p.parse_args(argv)
    cfg = _config(args)
    store = JsonlTraceStore(_trace_dir(args, cfg))
    session_dir = args.session_dir or session_dir_for(cfg.home, cfg.workspace)
    try:
        sid = _resolve_session(store, args.session)
        traces, upkeep = split_traces(store.load(sid))
        try:
            _, messages = JsonlSessionRepository(session_dir).read_messages(sid)
        except SessionNotFoundError:
            messages = []  # trace without a saved session (--no-save): timings only
    except (OSError, ValueError, SessionNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if not traces:
        print(f"error: session {sid} has no complete traces", file=sys.stderr)
        return 2
    if args.list:
        for i, t in enumerate(traces, start=1):
            r = t.root
            print(f"{i:>3}  {t.trace_id[:8]}  {r.attributes.get('outcome', '?'):16} "
                  f"{r.attributes.get('steps', 0):>3} step(s)  {r.duration_ms / 1000:.2f}s")
        return 0
    n = args.turn if args.turn < 0 else args.turn - 1
    if not -len(traces) <= n < len(traces) or args.turn == 0:
        print(f"error: session {sid} has {len(traces)} traced turn(s)", file=sys.stderr)
        return 2
    trace = traces[n]
    print(f"session {sid}  turn {n % len(traces) + 1}/{len(traces)}  trace {trace.trace_id}")
    if not messages:
        print("(no saved session file: message content is unavailable)")
    print(format_timeline(build_timeline(trace, messages, width=args.width)))
    index = trace.root.attributes.get("message_index")
    for extra in (u for u in upkeep if u.root.attributes.get("message_index") == index):
        print(f"\nmemory update after this turn  trace {extra.trace_id}")
        print(format_timeline(build_upkeep_timeline(extra)))
    return 0
