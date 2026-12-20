from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from ...application.ports import ToolContext
from ...domain import Effect, ToolOutput, ToolSpec
from ._workspace import Workspace, WorkspaceError

MAX_READ_LINES = 2000
MAX_READ_CHARS = 40_000  # a page never exceeds this; the model continues with offset
MAX_LIST_ENTRIES = 500


class ReadFileTool:
    spec = ToolSpec(
        name="read_file",
        description=(
            "Read a UTF-8 text file in the workspace. Returns lines prefixed with "
            f"line numbers. Reads up to {MAX_READ_LINES} lines (and about {MAX_READ_CHARS // 1000}k characters) "
            "per call; use offset/limit for more."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the workspace root"},
                "offset": {"type": "integer", "description": "1-based first line (default 1)"},
                "limit": {"type": "integer", "description": f"Max lines (default {MAX_READ_LINES})"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        effect=Effect.READ_ONLY,
        permission_key="path",
        offload=False,  # pages its own output; offloading it would make offloaded files unreadable
    )

    def __init__(self, workspace: Workspace) -> None:
        self._ws = workspace

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        return await asyncio.to_thread(self._read, input)

    def _read(self, input: Mapping[str, Any]) -> ToolOutput:
        try:
            path = self._ws.resolve(input["path"])
        except WorkspaceError as e:
            return ToolOutput.error(str(e))
        if not path.is_file():
            return ToolOutput.error(f"not a file: {input['path']}")
        offset = max(1, int(input.get("offset", 1)))
        limit = max(1, min(int(input.get("limit", MAX_READ_LINES)), MAX_READ_LINES))
        with path.open(encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        chunk = lines[offset - 1 : offset - 1 + limit]
        if not chunk:
            return ToolOutput(f"(no lines at offset {offset}; file has {len(lines)} lines)")
        numbered: list[str] = []
        size = 0
        for i, line in enumerate(chunk, start=offset):
            row = f"{i:>6}\t{line}"
            if numbered and size + len(row) + 1 > MAX_READ_CHARS:
                break
            if len(row) > MAX_READ_CHARS:  # one enormous line (minified data): cut it
                row = row[:MAX_READ_CHARS] + f" ... [line cut: {len(line)} chars]"
            numbered.append(row)
            size += len(row) + 1
        body = "\n".join(numbered)
        end = offset + len(numbered) - 1
        if end < len(lines):
            body += f"\n... ({len(lines) - end} more lines; continue with offset={end + 1})"
        return ToolOutput(body)


class ListDirTool:
    spec = ToolSpec(
        name="list_dir",
        description="List entries of a directory in the workspace. Directories end with '/'.",
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory relative to the workspace root (default '.')"},
            },
            "additionalProperties": False,
        },
        effect=Effect.READ_ONLY,
        permission_key="path",
    )

    def __init__(self, workspace: Workspace) -> None:
        self._ws = workspace

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        return await asyncio.to_thread(self._list, input)

    def _list(self, input: Mapping[str, Any]) -> ToolOutput:
        try:
            path = self._ws.resolve(input.get("path", "."))
        except WorkspaceError as e:
            return ToolOutput.error(str(e))
        if not path.is_dir():
            return ToolOutput.error(f"not a directory: {input.get('path', '.')}")
        entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        names = [p.name + ("/" if p.is_dir() else "") for p in entries[:MAX_LIST_ENTRIES]]
        if len(entries) > MAX_LIST_ENTRIES:
            names.append(f"... ({len(entries) - MAX_LIST_ENTRIES} more)")
        return ToolOutput("\n".join(names) or "(empty)")


class WriteFileTool:
    spec = ToolSpec(
        name="write_file",
        description=(
            "Create a file or overwrite it entirely with `content` (UTF-8, written exactly as given). "
            "Parent directories are created. Prefer edit_file for changing part of an existing file."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the workspace root"},
                "content": {"type": "string", "description": "Full file content"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        effect=Effect.WRITES,
        permission_key="path",
    )

    def __init__(self, workspace: Workspace) -> None:
        self._ws = workspace

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        return await asyncio.to_thread(self._write, input)

    def _write(self, input: Mapping[str, Any]) -> ToolOutput:
        try:
            path = self._ws.resolve_writable(input["path"])
        except WorkspaceError as e:
            return ToolOutput.error(str(e))
        if path.is_dir():
            return ToolOutput.error(f"is a directory: {input['path']}")
        existed = path.exists()
        content: str = input["content"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="")  # no newline translation
        verb = "Overwrote" if existed else "Created"
        return ToolOutput(f"{verb} {self._ws.relative(path)} ({len(content.splitlines())} lines).")


class EditFileTool:
    spec = ToolSpec(
        name="edit_file",
        description=(
            "Replace an exact string in an existing UTF-8 file. `old_string` must match the file "
            "exactly, including indentation, and must be unique unless `replace_all` is true; "
            "include surrounding lines to make it unique. Read the file first."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the workspace root"},
                "old_string": {"type": "string", "description": "Exact text to replace"},
                "new_string": {"type": "string", "description": "Replacement text"},
                "replace_all": {"type": "boolean", "description": "Replace every occurrence (default false)"},
            },
            "required": ["path", "old_string", "new_string"],
            "additionalProperties": False,
        },
        effect=Effect.WRITES,
        permission_key="path",
    )

    def __init__(self, workspace: Workspace) -> None:
        self._ws = workspace

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        return await asyncio.to_thread(self._edit, input)

    def _edit(self, input: Mapping[str, Any]) -> ToolOutput:
        try:
            path = self._ws.resolve_writable(input["path"])
        except WorkspaceError as e:
            return ToolOutput.error(str(e))
        if not path.is_file():
            return ToolOutput.error(f"not a file: {input['path']} (use write_file to create files)")
        old: str = input["old_string"]
        new: str = input["new_string"]
        replace_all = bool(input.get("replace_all", False))
        if not old:
            return ToolOutput.error("old_string must not be empty (use write_file to create or overwrite files)")
        if old == new:
            return ToolOutput.error("old_string and new_string are identical; nothing to change")
        try:
            text = path.read_bytes().decode("utf-8")  # bytes: keep the file's own line endings
        except UnicodeDecodeError:
            return ToolOutput.error(f"not a UTF-8 text file: {input['path']}")

        # Models write "\n"; match it against CRLF files and keep CRLF in the result.
        if old not in text and "\r\n" in text and "\r\n" not in old:
            old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
        count = text.count(old)
        if count == 0:
            return ToolOutput.error(
                f"old_string not found in {input['path']}. Re-read the file and copy the exact text, "
                "including whitespace."
            )
        if count > 1 and not replace_all:
            return ToolOutput.error(
                f"old_string matches {count} places in {input['path']}; include more surrounding "
                "context to make it unique, or set replace_all=true."
            )
        first = text.index(old)
        updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
        path.write_bytes(updated.encode("utf-8"))

        replaced = count if replace_all else 1
        return ToolOutput(
            f"Edited {self._ws.relative(path)}: replaced {replaced} occurrence(s).\n"
            + _snippet(updated, first, new)
        )


def _snippet(text: str, offset: int, inserted: str, context: int = 2) -> str:
    """Numbered lines around the first replacement so the model can verify it."""
    lines = text.splitlines()
    start = text.count("\n", 0, offset) + 1
    end = start + inserted.count("\n")
    lo, hi = max(1, start - context), min(len(lines), end + context)
    return "\n".join(f"{i:>6}\t{lines[i - 1]}" for i in range(lo, hi + 1))
