"""See `uv run python scripts/trace_report.py --help`."""

import sys

from tracecode.trace_cli import report_main

if __name__ == "__main__":
    sys.exit(report_main())
