from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

# Directories that file search skips: VCS metadata, environments, caches, build output.
IGNORED_DIRS = frozenset(
    {
        ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
        ".pytest_cache", ".pytest_tmp", ".ruff_cache", ".mypy_cache", "dist", "build", ".tracecode",
    }
)

# Harness configuration lives here; the agent must not grant itself permissions
# by editing it with the file tools.
PROTECTED_DIR = ".tracecode"


class WorkspaceError(ValueError):
    pass


class Workspace:
    """Confines model-supplied paths to a root directory."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()

    def resolve(self, path: str) -> Path:
        # Model output is untrusted: resolve symlinks/`..` and reject escapes.
        target = (self.root / path).resolve()
        if not target.is_relative_to(self.root):
            raise WorkspaceError(f"path escapes the workspace: {path}")
        return target

    def resolve_writable(self, path: str) -> Path:
        target = self.resolve(path)
        rel = target.relative_to(self.root)
        if rel.parts and rel.parts[0] == PROTECTED_DIR:
            raise WorkspaceError(f"{PROTECTED_DIR}/ holds harness settings and cannot be modified by tools")
        return target

    def relative(self, path: Path) -> str:
        rel = path.relative_to(self.root).as_posix()
        return rel or "."

    def walk_files(self, start: Path) -> Iterator[Path]:
        """Files under `start` (a resolved path inside the root), skipping IGNORED_DIRS.

        Symlinked directories are not followed; symlinked files that point
        outside the workspace are skipped.
        """
        if start.is_file():
            yield start
            return
        for dirpath, dirnames, filenames in os.walk(start):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.is_symlink() and not path.resolve().is_relative_to(self.root):
                    continue
                yield path
