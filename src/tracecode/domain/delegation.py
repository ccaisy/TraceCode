"""Delegation to sub-agents (phase 6): roles, limits and the pure rules that keep a
sub-agent inside its parent's boundaries.

A sub-agent never gets more than its parent had:
- tools: role filter ∩ the parent's tools ∩ the tools the caller asked for (asking for
  one outside that set is an error, not a silent widening); a few tools are never
  delegated (the plan and memory tools belong to the conversation with the user);
- permissions: `PermissionPolicy.narrowed` (same rules, plus a deny for other tools);
- budget: its output tokens are a share of what the parent turn has left, and what it
  spends is charged to the parent turn;
- nesting: depth is capped (`DelegationLimits.max_depth`), and each agent runs at most
  `max_concurrent` sub-agents at once.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from .plan import TODO_TOOL
from .policy import Budget, Usage
from .tools import Effect

SPAWN_TOOL = "spawn_agent"
# Conversation-level tools: the plan is the parent's, memories are the user's.
NEVER_DELEGATED = frozenset({TODO_TOOL, "remember", "forget", "recall", SPAWN_TOOL})


class DelegationError(ValueError):
    """The requested sub-agent cannot be started (unknown role, tool outside the role, no budget left)."""


@dataclass(frozen=True, slots=True)
class AgentRole:
    """A sub-agent template. `tools` (names) and `effects` both filter the parent's
    tools; None means no filter on that axis. `prompt` is appended to the sub-agent's
    system prompt."""

    name: str
    description: str  # shown to the parent model in the spawn_agent tool description
    prompt: str
    tools: frozenset[str] | None = None
    effects: frozenset[Effect] | None = None
    max_steps: int = 20

    def admits(self, name: str, effect: Effect) -> bool:
        if name in NEVER_DELEGATED:
            return False
        if self.tools is not None and name not in self.tools:
            return False
        return self.effects is None or effect in self.effects


_READ_ONLY = frozenset({Effect.READ_ONLY})

DEFAULT_ROLES: Mapping[str, AgentRole] = {
    "explorer": AgentRole(
        "explorer",
        "read-only investigation (cannot run commands): find and read code, answer a question, report facts "
        "with file paths",
        "Role: explorer. You investigate and report. Your tools are read-only: you cannot change files or "
        "run commands, so you cannot compute over large data - say so if the task needs that. Start with the "
        "paths the task names (search only when it does not name them), read the parts that matter, and "
        "report facts with file paths and line numbers; quote only short key snippets.",
        effects=_READ_ONLY,
        max_steps=20,
    ),
    "worker": AgentRole(
        "worker",
        "makes a well-defined change: writes and edits files, runs commands and tests",
        "Role: worker. You carry out one well-defined change and change only what the task asks for. When "
        "you change code, run the relevant tests; for other files (docs, data, config) check only what the "
        "task asks. Report the files you changed, what you changed, and how you verified it.",
        max_steps=30,
    ),
    "reviewer": AgentRole(
        "reviewer",
        "read-only review of code or a change (cannot run commands or tests): bugs, regressions, missed "
        "requirements",
        "Role: reviewer. You review code or a change for correctness bugs, regressions and missed "
        "requirements. Your tools are read-only: you cannot run code or tests. Report concrete problems "
        "ordered by severity, each with file:line, why it is wrong and a suggested fix. Say plainly when you "
        "found nothing; do not pad the report with style remarks.",
        effects=_READ_ONLY,
        max_steps=20,
    ),
}


@dataclass(frozen=True, slots=True)
class DelegationLimits:
    max_depth: int = 1  # 1 = the main agent can delegate, sub-agents cannot
    max_concurrent: int = 4  # sub-agents one agent runs at once; more calls wait for a slot
    max_steps: int = 30  # hard cap on a sub-agent's steps, whatever the role or caller asks

    def __post_init__(self) -> None:
        if self.max_depth < 0 or self.max_concurrent < 1 or self.max_steps < 1:
            raise ValueError("delegation limits: need max_depth >= 0, max_concurrent >= 1, max_steps >= 1")


def child_tools(
    role: AgentRole, available: Mapping[str, Effect], requested: Sequence[str] | None = None,
) -> frozenset[str]:
    """The tool names a sub-agent of `role` gets out of the parent's `available` tools
    (name -> effect). `requested` narrows further; a name outside the role's set is an error."""
    admitted = frozenset(name for name, effect in available.items() if role.admits(name, effect))
    if requested is None:
        chosen = admitted
    else:
        outside = sorted(set(requested) - admitted)
        if outside:
            raise DelegationError(
                f"tools not available to the {role.name} role here: {', '.join(outside)} "
                f"(available: {', '.join(sorted(admitted)) or 'none'})"
            )
        chosen = frozenset(requested)
    if not chosen:
        raise DelegationError(f"the {role.name} role has no tools available here")
    return chosen


def child_budget(
    parent: Budget, spent: Usage, role: AgentRole, limits: DelegationLimits,
    requested_steps: int | None = None, parallel: int = 1,
) -> Budget:
    """A sub-agent's budget, carved out of its parent turn's.

    Steps: the request (default: the role's), capped by `limits.max_steps`. Output
    tokens (only when the parent has a cap): an equal share, among the `parallel`
    sub-agents started in the same step, of what the parent turn has left - so
    siblings together can never overspend it."""
    steps = min(role.max_steps if requested_steps is None else requested_steps, limits.max_steps)
    if steps < 1:
        raise DelegationError("max_steps must be at least 1")
    tokens: int | None = None
    if parent.max_output_tokens is not None:
        remaining = parent.max_output_tokens - spent.output_tokens
        tokens = remaining // max(1, parallel)
        if tokens <= 0:
            raise DelegationError("the turn's output-token budget is used up; no budget left for a sub-agent")
    return Budget(max_steps=steps, max_output_tokens=tokens)


def describe_roles(roles: Iterable[AgentRole]) -> str:
    """One line per role, sorted by name (byte-stable tool descriptions)."""
    return "\n".join(f"- {r.name}: {r.description}" for r in sorted(roles, key=lambda r: r.name))
