"""Selecting and grouping journal entries."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date

from .journal import Entry
from .money import fmt_money


def filter_entries(
    entries: Iterable[Entry],
    *,
    account: str | None = None,
    min_cents: int | None = None,
    max_cents: int | None = None,
    start: date | None = None,
    end: date | None = None,
    tag: str | None = None,
    text: str | None = None,
) -> list[Entry]:
    """Entries matching all given criteria. `start` and `end` are both inclusive."""
    result = []
    for e in entries:
        if account is not None and not any(line.account == account for line in e.lines):
            continue
        if min_cents is not None and e.amount < min_cents:
            continue
        if max_cents is not None and e.amount > max_cents:
            continue
        if start is not None and e.date < start:
            continue
        if end is not None and e.date > end:
            continue
        if tag is not None and tag not in e.tags:
            continue
        if text is not None and text.lower() not in e.memo.lower():
            continue
        result.append(e)
    return result


def group_by_month(entries: Iterable[Entry]) -> dict[str, list[Entry]]:
    groups: dict[str, list[Entry]] = defaultdict(list)
    for e in entries:
        groups[f"{e.date.year}-{e.date.month:02d}"].append(e)
    return dict(sorted(groups.items()))


def largest(entries: Iterable[Entry], n: int = 3) -> list[Entry]:
    """The n biggest entries, biggest first; ties keep the earlier entry first."""
    return sorted(entries, key=lambda e: (-e.amount, e.date, e.id))[:n]


def describe(entry: Entry) -> str:
    return f"{entry.date.isoformat()} {entry.id} {entry.memo} {fmt_money(entry.amount)}"
