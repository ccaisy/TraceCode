"""Planning tool (phase 4): `todo_write(items)` replaces the whole plan.

The tool keeps no state: the plan is the input of the last successful call,
read back from the session (`domain.plan.latest_plan`) by the plan reminder,
the compactor and `/plan`. Its result is the rendered plan, so every change
shows up in the next user message as a short checklist.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...application.ports import ToolContext
from ...domain import (
    TODO_TOOL,
    Effect,
    ToolOutput,
    ToolSpec,
    is_finished,
    parse_plan,
    plan_progress,
    render_plan,
)
from ...domain.plan import MAX_ITEM_CHARS, STATUS_VALUES


class TodoWriteTool:
    spec = ToolSpec(
        name=TODO_TOOL,
        description=(
            "Create or update your task plan. Pass the complete list every time (it replaces the previous "
            "one). Use it for work that takes more than a few steps: 3-10 concrete items, exactly one "
            "in_progress while you work on it, marked done as soon as it is finished (and verified, when "
            "that applies). Add items you discover; remove ones that no longer apply."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string",
                                        "description": f"The step, imperative (max {MAX_ITEM_CHARS} chars)"},
                            "status": {"type": "string", "enum": STATUS_VALUES},
                        },
                        "required": ["content", "status"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["items"],
            "additionalProperties": False,
        },
        effect=Effect.READ_ONLY,  # touches nothing outside the conversation
    )

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        try:
            plan = parse_plan(input.get("items"))
        except ValueError as e:
            return ToolOutput.error(f"Plan not updated: {e}")
        if not plan:
            return ToolOutput("Plan cleared.")
        tail = " All items are done." if is_finished(plan) else ""
        return ToolOutput(f"Plan updated ({plan_progress(plan)}).{tail}\n{render_plan(plan)}")
