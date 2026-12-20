"""`/memory` REPL command: let the user see and delete what the agent remembers.

User deletes are physical (`purge`, all versions) - unlike the model's `forget`,
which only retracts. Irreversible actions ask for confirmation first.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime

from ...application import MemoryCurator, MemoryNotFoundError, MemoryService
from ...domain import MemoryInvariantError, MemoryItem, MemoryStatus

USAGE = (
    "/memory [list] [--all]      memories visible here (--all: include superseded / retracted)\n"
    "/memory history <id>        all versions of a memory\n"
    "/memory restore <id>        undo a retraction made by the agent\n"
    "/memory forget <id>         permanently delete a memory and all its versions\n"
    "/memory clear [--workspace] permanently delete all your memories (or only this workspace's)\n"
    "/memory reindex             re-embed memories after changing the embedding model\n"
    "/memory consolidate         merge memories that say the same thing (one model call)\n"
    "/memory sweep               apply the privacy rules to stored memories (purges matching history)"
)

Confirm = Callable[[str], Awaitable[bool]]


def _when(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d")


def format_row(m: MemoryItem) -> str:
    scope = "ws" if m.workspace_id else "user"
    line = f"{m.id}  {_when(m.created_at)}  {m.kind.value:<10} {scope:<4} {m.content}"
    if m.status is not MemoryStatus.ACTIVE:
        until = _when(m.valid_to) if m.valid_to is not None else ""
        line += f"  [{m.status.value}; valid {_when(m.valid_from)}..{until}]"
    return line


async def handle_memory_command(
    memory: MemoryService, args: str, confirm: Confirm, curator: MemoryCurator | None = None
) -> str:
    parts = args.split()
    cmd, rest = (parts[0], parts[1:]) if parts else ("list", [])
    if cmd.startswith("--"):  # `/memory --all`
        cmd, rest = "list", parts

    if cmd == "list":
        items = await memory.list(include_inactive="--all" in rest)
        if not items:
            return "(no memories)"
        return "\n".join(format_row(m) for m in items)

    if cmd == "clear":
        workspace_only = "--workspace" in rest
        what = "all memories of this workspace" if workspace_only else "ALL your memories in every workspace"
        if not await confirm(f"Permanently delete {what}? [y/N] "):
            return "(cancelled)"
        return f"(deleted {await memory.purge_all(workspace_only=workspace_only)} memories)"

    if cmd == "reindex":
        if memory.embedder is None:
            return "(no embedding model configured; set TRACECODE_EMBEDDING=api or local)"
        return f"(re-embedded {await memory.reindex()} memories with {memory.embedder.name})"

    if cmd == "consolidate":
        if curator is None:
            return "(automatic memory updates are disabled; set TRACECODE_MEMORY_EXTRACT=on)"
        report = await curator.consolidate()
        if report.error:
            return f"(consolidation failed: {report.error})"
        if not report.merged:
            return f"(nothing merged; {report.groups} candidate group(s) checked)"
        return "\n".join(f"(merged {', '.join(ids)} -> {new})" for ids, new in report.merged)

    if cmd == "sweep":
        if not await confirm("Purge every memory (and its history) that matches a privacy rule? [y/N] "):
            return "(cancelled)"
        result = await memory.sweep_sensitive()
        return f"(purged {result.purged} rows; stored {result.rewritten} redacted copies)"

    if cmd in ("history", "restore", "forget"):
        if len(rest) != 1:
            return f"usage: /memory {cmd} <id>"
        item = await memory.resolve(rest[0])
        if item is None:
            return f"(no memory matches {rest[0]!r})"
        if cmd == "history":
            return "\n".join(format_row(m) for m in await memory.history(item.id))
        if cmd == "restore":
            try:
                restored = await memory.restore(item.id)
            except MemoryInvariantError as e:
                return f"(cannot restore: {e})"
            return f"(restored) {format_row(restored)}"
        versions = await memory.history(item.id)
        if not await confirm(f"Permanently delete {item.id} ({len(versions)} version(s))? [y/N] "):
            return "(cancelled)"
        try:
            return f"(deleted {await memory.purge(item.id)} rows)"
        except MemoryNotFoundError:
            return "(already deleted)"

    return USAGE
