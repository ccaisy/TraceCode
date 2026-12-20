"""Command line: python -m textkit.cli snake "Some Text"."""

import argparse

from .case import to_camel, to_kebab, to_pascal, to_snake
from .slug import slugify

COMMANDS = {
    "camel": to_camel,
    "kebab": to_kebab,
    "pascal": to_pascal,
    "slug": slugify,
    "snake": to_snake,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="textkit")
    parser.add_argument("command", choices=sorted(COMMANDS))
    parser.add_argument("text")
    args = parser.parse_args(argv)
    print(COMMANDS[args.command](args.text))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
