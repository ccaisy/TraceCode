"""Exit 1 if a public function in textkit/case.py has no docstring."""

import inspect
import sys

import textkit.case as module

missing = [
    name for name, fn in inspect.getmembers(module, inspect.isfunction)
    if not name.startswith("_") and fn.__module__ == module.__name__ and not (fn.__doc__ or "").strip()
]
if missing:
    print("missing docstrings:", ", ".join(missing))
    sys.exit(1)
print("all public functions documented")
