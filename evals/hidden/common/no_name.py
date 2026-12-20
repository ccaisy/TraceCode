"""Exit 1 if NAME appears in any .py file under the current directory: python no_name.py NAME."""

import pathlib
import sys

name = sys.argv[1]
hits = [
    f"{path}:{n}"
    for path in sorted(pathlib.Path(".").rglob("*.py"))
    if path.name != "no_name.py" and "__pycache__" not in path.parts
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
    if name in line
]
if hits:
    print(f"{name} still referenced:", *hits, sep="\n  ")
    sys.exit(1)
print(f"no references to {name}")
