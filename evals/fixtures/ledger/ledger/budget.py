"""Budgets: planned amounts per expense account and the variance against actual spending."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .errors import LedgerError
from .journal import Journal
from .money import fmt_money


@dataclass(frozen=True, slots=True)
class Variance:
    account: str
    planned: int
    actual: int

    @property
    def remaining(self) -> int:
        return self.planned - self.actual

    @property
    def used_pct(self) -> int:
        """Share of the plan already used, rounded down; 0 when nothing was planned."""
        return self.actual * 100 // self.planned if self.planned else 0

    @property
    def over(self) -> bool:
        return self.actual > self.planned

    def describe(self) -> str:
        state = "OVER" if self.over else "ok"
        return (
            f"{self.account}: planned {fmt_money(self.planned)}, spent {fmt_money(self.actual)}, "
            f"left {fmt_money(self.remaining)} ({self.used_pct}%) {state}"
        )


class Budget:
    def __init__(self) -> None:
        self._plan: dict[str, int] = {}

    def set(self, account: str, cents: int) -> None:
        if cents < 0:
            raise LedgerError("a budget cannot be negative")
        self._plan[account] = cents

    def planned(self, account: str) -> int:
        return self._plan.get(account, 0)

    def total(self) -> int:
        return sum(self._plan.values())

    def accounts(self) -> list[str]:
        return sorted(self._plan)

    def scale(self, percent: int) -> Budget:
        """A copy with every amount scaled by percent / 100 (rounded half up)."""
        out = Budget()
        for account, cents in self._plan.items():
            out.set(account, (cents * percent + 50) // 100)
        return out

    def variances(self, journal: Journal, as_of: date | None = None) -> list[Variance]:
        return [Variance(a, self._plan[a], journal.balance_of(a, as_of)) for a in self.accounts()]

    def overspent(self, journal: Journal, as_of: date | None = None) -> list[Variance]:
        return [v for v in self.variances(journal, as_of) if v.over]

    def report(self, journal: Journal, as_of: date | None = None) -> str:
        return "\n".join(v.describe() for v in self.variances(journal, as_of))
