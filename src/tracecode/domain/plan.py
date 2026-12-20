"""Task plans (phase 4): what the `todo_write` tool maintains.

The plan has no storage of its own. It is the input of the last successful
`todo_write` call in the session, so it follows the session everywhere the
session goes (resume, compaction, replay) and stays append-only like it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .messages import Message

TODO_TOOL = "todo_write"
MAX_PLAN_ITEMS = 30
MAX_ITEM_CHARS = 300


class PlanStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"


_MARK = {PlanStatus.PENDING: "[ ]", PlanStatus.IN_PROGRESS: "[>]", PlanStatus.DONE: "[x]"}
# Accepted on input: models trained on other harnesses write "completed" even when the
# schema says "done" (seen in the first real run), and a rejected plan costs a step.
STATUS_ALIASES = {"completed": PlanStatus.DONE, "complete": PlanStatus.DONE}
STATUS_VALUES = [*(s.value for s in PlanStatus), *STATUS_ALIASES]


@dataclass(frozen=True, slots=True)
class PlanItem:
    content: str
    status: PlanStatus = PlanStatus.PENDING


def parse_plan(items: Any) -> tuple[PlanItem, ...]:
    """Validate `todo_write` input items; raises ValueError with a message for the model."""
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    if len(items) > MAX_PLAN_ITEMS:
        raise ValueError(f"at most {MAX_PLAN_ITEMS} items; merge small steps")
    plan: list[PlanItem] = []
    for i, raw in enumerate(items):
        if not isinstance(raw, Mapping):
            raise ValueError(f"items[{i}] must be an object")
        content = str(raw.get("content", "")).strip()
        if not content:
            raise ValueError(f"items[{i}].content is empty")
        if len(content) > MAX_ITEM_CHARS:
            raise ValueError(f"items[{i}].content is longer than {MAX_ITEM_CHARS} characters")
        value = raw.get("status", PlanStatus.PENDING.value)
        try:
            status = STATUS_ALIASES.get(value) or PlanStatus(value)
        except (TypeError, ValueError):  # TypeError: an unhashable value from raw history
            raise ValueError(f"items[{i}].status must be one of {[s.value for s in PlanStatus]}") from None
        plan.append(PlanItem(content, status))
    if sum(1 for p in plan if p.status is PlanStatus.IN_PROGRESS) > 1:
        raise ValueError("only one item may be in_progress at a time")
    return tuple(plan)


def render_plan(plan: Sequence[PlanItem]) -> str:
    if not plan:
        return "(empty plan)"
    return "\n".join(f"{_MARK[p.status]} {p.content}" for p in plan)


def plan_progress(plan: Sequence[PlanItem]) -> str:
    done = sum(1 for p in plan if p.status is PlanStatus.DONE)
    return f"{done}/{len(plan)} done"


def is_finished(plan: Sequence[PlanItem]) -> bool:
    return all(p.status is PlanStatus.DONE for p in plan)


@dataclass(frozen=True, slots=True)
class PlanState:
    plan: tuple[PlanItem, ...]
    message_index: int  # the assistant message that wrote it
    steps_since: int  # assistant messages after that one


def latest_plan(messages: Sequence[Message]) -> PlanState | None:
    """The plan written by the last `todo_write` call that succeeded, or None."""
    failed: set[str] = set()
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.role == "user":
            failed.update(r.call_id for r in message.tool_results if r.is_error)
            continue
        for call in reversed(message.tool_calls):
            if call.name != TODO_TOOL or call.id in failed or call.input is None:
                continue
            try:
                plan = parse_plan(call.input.get("items"))
            except ValueError:
                continue
            steps = sum(1 for m in messages[index + 1:] if m.role == "assistant")
            return PlanState(plan, index, steps)
    return None
