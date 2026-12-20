"""Memory tools: the model decides when to read and write long-term memory.

- recall(query, limit?, as_of?)     search memories; `as_of` looks at past versions
- remember(content, kind?, ...)     store a memory, or a new version via `replaces`
- forget(id)                        soft delete (the user can restore or purge it)

`remember` and `forget` are WRITES tools; bootstrap allows them by default since
they only touch the memory store and every change can be undone. User deny/ask
rules still win (PermissionPolicy precedence).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ...application import MemoryNotFoundError, MemoryService, describe
from ...application.ports import ToolContext
from ...domain import Effect, MemoryInvariantError, MemoryKind, MemoryScope, Provenance, ToolOutput, ToolSpec

_KINDS = [k.value for k in MemoryKind]
_SCOPES = [s.value for s in MemoryScope]
MAX_RECALL = 20


def _parse_date(value: str, field: str) -> float:
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()
    except ValueError as e:
        raise ValueError(f"{field} must be a date like 2026-10-01, got {value!r}") from e


class RecallTool:
    spec = ToolSpec(
        name="recall",
        description=(
            "Search long-term memory (user preferences, facts, past episodes, and procedures for this "
            "workspace) saved in earlier sessions. Relevant memories are often already shown in a <memory> "
            "block in the user message; use this to look for more. Pass as_of to see what was true on a past "
            "date, including memories that have since been replaced."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for (keywords or a question)"},
                "limit": {"type": "integer", "description": f"Max results, 1-{MAX_RECALL} (default 5)"},
                "as_of": {"type": "string", "description": "Optional date YYYY-MM-DD for a point-in-time view"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        effect=Effect.READ_ONLY,
    )

    def __init__(self, memory: MemoryService) -> None:
        self._memory = memory

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        try:
            as_of = _parse_date(input["as_of"], "as_of") if input.get("as_of") else None
        except ValueError as e:
            return ToolOutput.error(str(e))
        limit = max(1, min(int(input.get("limit", 5)), MAX_RECALL))
        recalled = await self._memory.recall(input["query"], limit=limit, as_of=as_of)
        if not recalled:
            return ToolOutput("(no matching memories)")
        await self._memory.mark_used([r.item.id for r in recalled])
        lines = []
        for r in recalled:
            status = "" if r.item.status.value == "active" else f" [{r.item.status.value}]"
            lines.append(f"- {describe(r.item)}{status}")
        return ToolOutput("\n".join(lines))


class RememberTool:
    spec = ToolSpec(
        name="remember",
        description=(
            "Save something worth knowing in future sessions: a stable user preference, a fact about the "
            "user or their environment, a notable episode, or a procedure for this workspace (how to build, "
            "test or deploy; how a recurring error was fixed). Do not save secrets, one-off details, or "
            "things already in the repository. Write the content in the language the user writes in, so "
            "later messages match it. If it updates an existing memory (e.g. the user upgraded "
            "Python), pass that memory's id as `replaces` so the old one is kept as history. Pass "
            "valid_since only when the user said when the fact started; never guess a date."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "One self-contained sentence"},
                "kind": {"type": "string", "enum": _KINDS, "description": "Default: fact"},
                "scope": {
                    "type": "string", "enum": _SCOPES,
                    "description": "user (all workspaces) or workspace (only here). Default: workspace for "
                                   "procedures, user otherwise",
                },
                "importance": {"type": "number", "description": "0-1, default 0.5"},
                "valid_since": {
                    "type": "string",
                    "description": "Date YYYY-MM-DD the fact started holding, only if the user said so",
                },
                "replaces": {"type": "string", "description": "Id of the memory this one updates"},
            },
            "required": ["content"],
            "additionalProperties": False,
        },
        effect=Effect.WRITES,
    )

    def __init__(self, memory: MemoryService) -> None:
        self._memory = memory

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        content = input["content"].strip()
        if not content:
            return ToolOutput.error("content must not be empty")
        importance = min(1.0, max(0.0, float(input.get("importance", 0.5))))
        try:
            valid_from = _parse_date(input["valid_since"], "valid_since") if input.get("valid_since") else None
            if input.get("replaces"):
                closed, item = await self._memory.revise(
                    input["replaces"], content, importance=importance if "importance" in input else None,
                    provenance=Provenance.MODEL, source_session=ctx.session_id, valid_from=valid_from,
                )
                return ToolOutput(f"saved {describe(item)}\n(replaces {closed.id}, kept as history)")
            item = await self._memory.remember(
                content,
                MemoryKind(input.get("kind", MemoryKind.FACT.value)),
                scope=MemoryScope(input["scope"]) if input.get("scope") else None,
                importance=importance,
                provenance=Provenance.MODEL,
                source_session=ctx.session_id,
                valid_from=valid_from,
            )
        except MemoryNotFoundError:
            return ToolOutput.error(f"no memory with id {input['replaces']!r}")
        except (MemoryInvariantError, ValueError) as e:
            return ToolOutput.error(str(e))
        return ToolOutput(f"saved {describe(item)}")


class ForgetTool:
    spec = ToolSpec(
        name="forget",
        description=(
            "Retract a memory that is wrong or that the user asked you to forget. It stops being recalled; "
            "the user can still restore or permanently delete it with /memory. To record a change instead "
            "(the fact used to be true), use remember with `replaces`."
        ),
        input_schema={
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Memory id, e.g. from [mem:<id>]"}},
            "required": ["id"],
            "additionalProperties": False,
        },
        effect=Effect.WRITES,
    )

    def __init__(self, memory: MemoryService) -> None:
        self._memory = memory

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        memory_id = input["id"].strip().removeprefix("mem:")
        try:
            item = await self._memory.forget(memory_id)
        except MemoryNotFoundError:
            return ToolOutput.error(f"no memory with id {memory_id!r}")
        except MemoryInvariantError as e:
            return ToolOutput.error(str(e))
        return ToolOutput(f"retracted {item.id}: {item.content}")


def memory_tools(memory: MemoryService) -> list:
    return [RecallTool(memory), RememberTool(memory), ForgetTool(memory)]
