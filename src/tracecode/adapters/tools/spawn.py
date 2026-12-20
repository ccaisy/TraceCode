"""spawn_agent (phase 6): delegate a subtask to a sub-agent and get its report back.

A thin adapter over `application.subagent.SubagentRunner`: it validates and forwards
the call. Several spawn_agent calls in one response run concurrently (the loop runs a
step's tool calls in parallel; the runner caps how many sub-agents run at once).

Effect: READ_ONLY. Starting a sub-agent changes nothing by itself, and every tool call
the sub-agent makes is checked against its own (narrowed) policy. The permission key is
the role, so settings can still say e.g. `"deny": ["spawn_agent(worker)"]`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...application.ports import ToolContext
from ...application.subagent import SubagentRunner
from ...domain import SPAWN_TOOL, Effect, ToolOutput, ToolSpec, describe_roles


class SpawnAgentTool:
    def __init__(self, runner: SubagentRunner) -> None:
        self.runner = runner
        roles = sorted(runner.roles)
        self.spec = ToolSpec(
            name=SPAWN_TOOL,
            description=(
                "Start a sub-agent on a self-contained subtask and wait for its final report. The sub-agent "
                "starts with an empty context: `task` is all it knows, so include the goal, the relevant paths, "
                "constraints, and what the report should contain. You get back only that report (plus its "
                "outcome and token usage), not its tool outputs. Several spawn_agent calls in the same response "
                "run in parallel - use that for independent pieces of work. Roles:\n"
                + describe_roles(runner.roles.values())
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "task": {"type": "string", "description": "Complete instructions for the sub-agent"},
                    "role": {"type": "string", "enum": roles, "description": "Which kind of sub-agent to start"},
                    "tools": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Optional: restrict the sub-agent to these tools (a subset of its role's)",
                    },
                    "max_steps": {
                        "type": "integer",
                        "description": f"Optional step budget (at most {runner.limits.max_steps})",
                    },
                },
                "required": ["task", "role"],
                "additionalProperties": False,
            },
            effect=Effect.READ_ONLY,
            permission_key="role",
            offload=True,
        )

    async def run(self, input: Mapping[str, Any], ctx: ToolContext) -> ToolOutput:
        tools = input.get("tools")
        return await self.runner.run(
            str(input["task"]), str(input["role"]), ctx,
            tools=list(tools) if tools is not None else None,
            max_steps=input.get("max_steps"),
        )
