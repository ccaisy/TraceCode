"""Mid-conversation reminders (phase 4).

A reminder is short harness guidance added to a user message - the turn's prompt
or a tool-results message - *before* it is appended to the session, wrapped in
`<system-reminder>`. Stored like any other content, so later requests keep a
byte-identical prefix; the system prompt is never touched.

Reminder sources are pure functions of the session and the turn's progress.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..domain import (
    Session,
    is_finished,
    latest_plan,
    plan_progress,
    render_plan,
)


@dataclass(frozen=True, slots=True)
class ReminderContext:
    session: Session
    step: int  # model calls already made in this turn (0 at the turn's prompt)
    max_steps: int


class ReminderPort(Protocol):
    source: str

    def remind(self, ctx: ReminderContext) -> str | None: ...


class BudgetReminder:
    """Warn when the turn's step budget is nearly used up, so the model wraps up
    with a useful answer instead of being cut off mid-task."""

    source = "budget"

    def __init__(self, warn_at: int = 3) -> None:
        self.warn_at = warn_at

    def remind(self, ctx: ReminderContext) -> str | None:
        if ctx.step == 0:
            return None
        left = ctx.max_steps - ctx.step
        if left == 1:
            return ("This is your last model call in this turn: tool calls you make now will not run. "
                    "Reply with what you did, what you verified, and what is left.")
        if left == self.warn_at:
            return (f"Only {left} model calls are left in this turn. Finish the current item and leave "
                    "the work in a consistent state; then summarize what is done and what remains.")
        return None


class PlanReminder:
    """Keep the plan (todo_write) in view:

    - at a new prompt, if the current plan still has open items, show it;
    - mid-turn, every `stale_after` steps without a plan update, show it and ask
      for an update;
    - once per turn, after `nudge_after` steps with no plan at all, suggest one.
    """

    source = "plan"

    def __init__(self, stale_after: int = 8, nudge_after: int = 6) -> None:
        self.stale_after = stale_after
        self.nudge_after = nudge_after

    def remind(self, ctx: ReminderContext) -> str | None:
        state = latest_plan(ctx.session.messages)
        if state is None:
            if self.nudge_after and ctx.step == self.nudge_after:
                return ("This task is taking several steps and has no plan. If more work remains, write a "
                        "short plan with todo_write and keep it updated.")
            return None
        if is_finished(state.plan):
            return None
        if ctx.step == 0:
            return (f"Current plan ({plan_progress(state.plan)}) from earlier in this conversation:\n"
                    f"{render_plan(state.plan)}\nUpdate it with todo_write if this request changes it.")
        if self.stale_after and state.steps_since and state.steps_since % self.stale_after == 0:
            return (f"Plan check: the plan has not been updated for {state.steps_since} steps "
                    f"({plan_progress(state.plan)}):\n{render_plan(state.plan)}\n"
                    "If you have finished items or the plan changed, update it with todo_write.")
        return None
