"""See `uv run python scripts/replay.py --help`."""

import sys

from tracecode.trace_cli import replay_main

if __name__ == "__main__":
    sys.exit(replay_main())
