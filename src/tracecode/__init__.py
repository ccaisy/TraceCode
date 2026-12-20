"""TraceCode - a layered agent harness (domain / application / adapters)."""

__version__ = "0.1.0"


def main() -> None:
    from .bootstrap import main as _main

    raise SystemExit(_main())
