"""Replay one eval attempt: its check results, then the timeline of each turn.

    uv run python -m evals.replay RUN TASK_ID [--attempt N] [--turn N]

RUN is a run id, id prefix, result file or "latest". Wraps scripts/replay.py
(`tracecode.trace_cli.replay_main`) pointed at the run's own trace and session dirs.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tracecode.trace_cli import replay_main

from . import RESULTS_DIR
from .results import load_run, resolve_run


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m evals.replay", description="Replay one eval attempt.")
    p.add_argument("run", help="run id, id prefix, result file, or 'latest'")
    p.add_argument("task", help="task id")
    p.add_argument("--attempt", type=int, default=1, help="1-based attempt number (default 1)")
    p.add_argument("--turn", type=int, help="only this turn (1-based; default: every turn)")
    p.add_argument("--width", type=int, default=160)
    p.add_argument("--results-dir", type=Path, default=RESULTS_DIR)
    args = p.parse_args(argv)
    try:
        run = load_run(resolve_run(args.run, args.results_dir))
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    matches = [a for a in run.attempts if a.task_id == args.task and a.attempt == args.attempt - 1]
    if not matches:
        known = sorted({a.key for a in run.attempts if a.task_id == args.task})
        hint = f" (recorded: {', '.join(known)})" if known else ""
        print(f"error: no attempt {args.task}#{args.attempt} in run {run.header.run_id}{hint}", file=sys.stderr)
        return 2
    a = matches[0]
    print(f"run {run.header.run_id} ({run.header.label})  task {a.key}  "
          f"{'PASS' if a.passed else 'FAIL ' + str(a.failure)}  outcome {a.outcome}")
    if a.error:
        print(f"error: {a.error}")
    for c in a.checks:
        detail = " ".join(str(c.get("detail", "")).split())
        print(f"  [{c['status']:>5}] {c['check']}" + (f": {detail[:args.width]}" if detail else ""))
    if a.workspace:
        print(f"workspace kept at {a.workspace}")
    if not a.session_id or not a.trace_ids:
        print("(no trace recorded for this attempt)")
        return 0
    assert run.artifacts is not None
    base = ["--trace-dir", str(run.artifacts / "traces"), "--session-dir", str(run.artifacts / "sessions"),
            "--width", str(args.width), a.session_id]
    turns = [args.turn] if args.turn else list(range(1, len(a.trace_ids) + 1))
    code = 0
    for turn in turns:
        print()
        code = replay_main([*base, "--turn", str(turn)]) or code
    return code


if __name__ == "__main__":
    raise SystemExit(main())
