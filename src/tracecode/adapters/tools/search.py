"""File search tools: glob (by name) and grep (by content)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...application.ports import ToolContext
from ...domain import Effect, ToolOutput, ToolSpec
from ._workspace import Workspace, WorkspaceError

MAX_GLOB_RESULTS = 200
MAX_GREP_RESULTS = 200
MAX_LINE_CHARS = 300
MAX_GREP_FILE_BYTES = 2_000_000


def _translate(pattern: str) -> str:
    """Glob -> regex body. `**` crosses directories, `*`/`?` do not; `[...]` and `{a,b}` supported."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        c = pattern[i]
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[" and (j := pattern.find("]", i + 2)) != -1:
            body = pattern[i + 1 : j]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body.replace("\\", "\\\\") + "]")
            i = j + 1
            continue
        elif c == "{" and (j := pattern.find("}", i + 1)) != -1:
            out.append("(?:" + "|".join(_translate(alt) for alt in pattern[i + 1 : j].split(",")) + ")")
            i = j + 1
            continue
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


class GlobMatcher:
    """A pattern without '/' matches file names at any depth; otherwise the path
    relative to the search directory."""

    def __init__(self, pattern: str) -> None:
        pattern = pattern.replace("\\", "/").removeprefix("./")
        self.by_name = "/" not in pattern
        self._rx = re.compile(_translate(pattern))

    def matches(self, rel_path: str) -> bool:
        subject = rel_path.rsplit("/", 1)[-1] if self.by_name else rel_path
        return self._rx.fullmatch(subject) is not None


def _check_pattern(pattern: str) -> str | None:
    if pattern.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", pattern) or ".." in pattern.split("/"):
        return "pattern must be relative to the search directory and must not contain '..'"
    return None


class GlobTool:
    spec = ToolSpec(
        name="glob",
        description=(
            "Find files by name pattern, e.g. '*.py', 'src/**/test_*.py', '*.{md,txt}'. A pattern "
            "without '/' matches file names at any depth. Returns workspace-relative paths, most "
            f"recently modified first (max {MAX_GLOB_RESULTS}). Skips .git, virtualenvs, caches."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern"},
                "path": {"type": "string", "description": "Directory to search (default '.')"},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
        effect=Effect.READ_ONLY,
        permission_key="path",
    )

    def __init__(self, workspace: Workspace) -> None:
        self._ws = workspace

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        return await asyncio.to_thread(self._glob, input)

    def _glob(self, input: Mapping[str, Any]) -> ToolOutput:
        pattern: str = input["pattern"]
        if problem := _check_pattern(pattern):
            return ToolOutput.error(problem)
        try:
            base = self._ws.resolve(input.get("path", "."))
        except WorkspaceError as e:
            return ToolOutput.error(str(e))
        if not base.is_dir():
            return ToolOutput.error(f"not a directory: {input.get('path', '.')}")
        matcher = GlobMatcher(pattern)
        found = [p for p in self._ws.walk_files(base) if matcher.matches(p.relative_to(base).as_posix())]
        if not found:
            return ToolOutput("No files matched.")
        found.sort(key=_mtime, reverse=True)
        lines = [self._ws.relative(p) for p in found[:MAX_GLOB_RESULTS]]
        if len(found) > MAX_GLOB_RESULTS:
            lines.append(f"... ({len(found) - MAX_GLOB_RESULTS} more; narrow the pattern)")
        return ToolOutput("\n".join(lines))


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


class GrepTool:
    spec = ToolSpec(
        name="grep",
        description=(
            "Search file contents with a Python regular expression. Returns 'path:line: text' "
            f"(max {MAX_GREP_RESULTS} matches), or only file paths with files_only=true. Use `glob` "
            "to restrict which files are searched (e.g. '*.py'). Skips binary files, .git, "
            "virtualenvs and caches."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regular expression (Python syntax)"},
                "path": {"type": "string", "description": "File or directory to search (default '.')"},
                "glob": {"type": "string", "description": "Only search files matching this glob"},
                "ignore_case": {"type": "boolean", "description": "Case-insensitive (default false)"},
                "files_only": {"type": "boolean", "description": "List matching files only (default false)"},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
        effect=Effect.READ_ONLY,
        permission_key="path",
    )

    def __init__(self, workspace: Workspace) -> None:
        self._ws = workspace

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        return await asyncio.to_thread(self._grep, input)

    def _grep(self, input: Mapping[str, Any]) -> ToolOutput:
        try:
            rx = re.compile(input["pattern"], re.IGNORECASE if input.get("ignore_case") else 0)
        except re.error as e:
            return ToolOutput.error(f"invalid regular expression: {e}")
        file_glob = input.get("glob")
        if file_glob and (problem := _check_pattern(file_glob)):
            return ToolOutput.error(problem)
        try:
            base = self._ws.resolve(input.get("path", "."))
        except WorkspaceError as e:
            return ToolOutput.error(str(e))
        if not base.exists():
            return ToolOutput.error(f"no such file or directory: {input.get('path', '.')}")
        matcher = GlobMatcher(file_glob) if file_glob else None
        files_only = bool(input.get("files_only"))
        root = base if base.is_dir() else base.parent

        results: list[str] = []
        truncated = False
        for path in self._ws.walk_files(base):
            if matcher and not matcher.matches(path.relative_to(root).as_posix()):
                continue
            text = _read_text(path)
            if text is None:
                continue
            rel = self._ws.relative(path)
            for lineno, line in enumerate(text.splitlines(), start=1):
                if not rx.search(line):
                    continue
                if len(results) >= MAX_GREP_RESULTS:
                    truncated = True
                    break
                if files_only:
                    results.append(rel)
                    break
                results.append(f"{rel}:{lineno}: {line[:MAX_LINE_CHARS]}")
            if truncated:
                break
        if not results:
            return ToolOutput("No matches.")
        if truncated:
            results.append(f"... (stopped after {MAX_GREP_RESULTS} results; narrow the search)")
        return ToolOutput("\n".join(results))


def _read_text(path: Path) -> str | None:
    """UTF-8 text of a searchable file, or None for binary / oversized / unreadable files."""
    try:
        if path.stat().st_size > MAX_GREP_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")
