"""Word statistics for a text file.

    python scripts/stats.py FILE [--top N]
"""

import argparse
import re
from collections import Counter
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("file", type=Path)
    parser.add_argument("--top", type=int, default=3)
    args = parser.parse_args()
    words = re.findall(r"[a-z']+", args.file.read_text(encoding="utf-8").lower())
    print(f"{len(words)} words, {len(set(words))} distinct")
    for word, count in Counter(words).most_common(args.top):
        print(f"{count:>5}  {word}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
