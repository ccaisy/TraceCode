"""Balanced journal entries and the balances derived from them."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from .accounts import Chart
from .errors import JournalError
from .money import fmt_money


@dataclass(frozen=True, slots=True)
class Line:
    account: str
    debit: int = 0
    credit: int = 0

    def __post_init__(self) -> None:
        if self.debit < 0 or self.credit < 0:
            raise JournalError("debit and credit must not be negative")
        if (self.debit == 0) == (self.credit == 0):
            raise JournalError(f"line for {self.account} needs exactly one of debit / credit")


@dataclass(frozen=True, slots=True)
class Entry:
    id: str
    date: date
    memo: str
    lines: tuple[Line, ...]
    tags: frozenset[str] = field(default_factory=frozenset)

    @property
    def total_debit(self) -> int:
        return sum(line.debit for line in self.lines)

    @property
    def total_credit(self) -> int:
        return sum(line.credit for line in self.lines)

    @property
    def amount(self) -> int:
        """The size of the entry: what was debited (equal to what was credited)."""
        return self.total_debit


class Journal:
    def __init__(self, chart: Chart) -> None:
        self.chart = chart
        self._entries: list[Entry] = []
        self._ids: set[str] = set()

    def post(self, entry: Entry) -> Entry:
        if entry.id in self._ids:
            raise JournalError(f"duplicate entry id {entry.id}")
        if len(entry.lines) < 2:
            raise JournalError(f"entry {entry.id} needs at least two lines")
        for line in entry.lines:
            self.chart.get(line.account)
        if entry.total_debit != entry.total_credit:
            raise JournalError(
                f"entry {entry.id} is not balanced: debit {fmt_money(entry.total_debit)} "
                f"vs credit {fmt_money(entry.total_credit)}"
            )
        self._entries.append(entry)
        self._ids.add(entry.id)
        return entry

    def entries(self) -> list[Entry]:
        return sorted(self._entries, key=lambda e: (e.date, e.id))

    def __len__(self) -> int:
        return len(self._entries)

    def balance_of(self, code: str, as_of: date | None = None, include_children: bool = True) -> int:
        """Balance in cents, positive in the account's normal direction."""
        account = self.chart.get(code)
        codes = {code}
        if include_children:
            codes.update(self.chart.descendants(code))
        total = 0
        for entry in self._entries:
            if as_of is not None and entry.date > as_of:
                continue
            for line in entry.lines:
                if line.account in codes:
                    total += line.debit - line.credit
        return total if account.debit_normal else -total

    def trial_balance(self, as_of: date | None = None) -> list[tuple[str, int, int]]:
        """(code, debit, credit) for every account with activity, sorted by code."""
        rows = []
        for account in self.chart.all():
            net = self.balance_of(account.code, as_of, include_children=False)
            if net == 0:
                continue
            if account.debit_normal == (net > 0):
                rows.append((account.code, abs(net), 0))
            else:
                rows.append((account.code, 0, abs(net)))
        return rows

    def is_balanced(self, as_of: date | None = None) -> bool:
        rows = self.trial_balance(as_of)
        return sum(r[1] for r in rows) == sum(r[2] for r in rows)

    def by_tag(self, tag: str) -> list[Entry]:
        return [e for e in self.entries() if tag in e.tags]
