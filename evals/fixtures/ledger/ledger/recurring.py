"""Recurring schedules (rent, subscriptions ...)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .dates import add_months, is_business_day
from .errors import LedgerError
from .money import fmt_money


@dataclass(frozen=True, slots=True)
class Schedule:
    name: str
    start: date
    every: str  # "week" | "month"
    cents: int
    count: int | None = None  # None: endless

    def __post_init__(self) -> None:
        if self.every not in ("week", "month"):
            raise LedgerError(f"unknown interval {self.every!r}")
        if self.cents <= 0:
            raise LedgerError("amount must be positive")

    def occurrence(self, n: int) -> date:
        """The n-th due date (0-based). Monthly schedules keep the original day of month where they can."""
        if self.every == "week":
            return self.start + timedelta(weeks=n)
        return add_months(self.start, n)

    def due_dates(self, until: date) -> list[date]:
        """All due dates up to and including `until`."""
        out = []
        n = 0
        while self.count is None or n < self.count:
            d = self.occurrence(n)
            if d > until:
                break
            out.append(d)
            n += 1
        return out

    def next_due(self, after: date) -> date | None:
        """The first due date strictly after `after`, or None when the schedule has ended."""
        n = 0
        while self.count is None or n < self.count:
            d = self.occurrence(n)
            if d > after:
                return d
            n += 1
        return None

    def total_until(self, until: date) -> int:
        return len(self.due_dates(until)) * self.cents

    def describe(self) -> str:
        return f"{self.name}: {fmt_money(self.cents)} every {self.every} from {self.start.isoformat()}"


def shift_to_business_day(d: date) -> date:
    """Move a weekend date forward to Monday."""
    while not is_business_day(d):
        d += timedelta(days=1)
    return d
