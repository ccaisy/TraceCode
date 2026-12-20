"""Where offloaded tool outputs go (phase 4): `<workspace>/.tracecode/outputs/<name>.txt`.

Inside the workspace so the agent can page through them with read_file / grep;
under `.tracecode/` so the write tools cannot touch them and file search skips
them. A `.gitignore` keeps them out of the user's repository.
"""

from __future__ import annotations

import re
from pathlib import Path

from ._workspace import PROTECTED_DIR

OUTPUTS_DIR = f"{PROTECTED_DIR}/outputs"
_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


class WorkspaceOutputStore:
    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()
        self.directory = self.root / OUTPUTS_DIR

    def save(self, call_id: str, content: str) -> str:
        name = _SAFE.sub("_", call_id).strip("._") or "output"
        self.directory.mkdir(parents=True, exist_ok=True)
        ignore = self.directory / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")
        path = self.directory / f"{name}.txt"
        path.write_text(content, encoding="utf-8", newline="")
        return path.relative_to(self.root).as_posix()
