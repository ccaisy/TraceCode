"""Plain-text tables and financial statements."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from .journal import Journal
from .money import fmt_money


def render_table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    """Render an aligned text table. Numbers are right-aligned, everything else left-aligned.

    Column width is the longest cell including the header. A separator line of dashes follows the header.
    """
    cells = [[str(c) for c in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in cells:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def numeric(i: int) -> bool:
        return bool(rows) and all(isinstance(r[i], (int, float)) and not isinstance(r[i], bool) for r in rows)

    def fmt(row: Sequence[str]) -> str:
        parts = [c.rjust(widths[i]) if numeric(i) else c.ljust(widths[i]) for i, c in enumerate(row)]
        return "  ".join(parts).rstrip()

    lines = [fmt(list(headers)), "  ".join("-" * w for w in widths)]
    lines.extend(fmt(row) for row in cells)
    return "\n".join(lines)


def income_statement(journal: Journal, start: date, end: date) -> dict[str, int]:
    """Income, expenses and net profit between two dates (both inclusive), in cents."""
    income = expenses = 0
    for entry in journal.entries():
        if not start <= entry.date <= end:
            continue
        for line in entry.lines:
            kind = journal.chart.get(line.account).type
            if kind == "income":
                income += line.credit - line.debit
            elif kind == "expense":
                expenses += line.debit - line.credit
    return {"income": income, "expenses": expenses, "net": income - expenses}


def render_income_statement(journal: Journal, start: date, end: date) -> str:
    s = income_statement(journal, start, end)
    return "\n".join(
        [
            f"Income statement {start.isoformat()} .. {end.isoformat()}",
            f"  Income    {fmt_money(s['income'])}",
            f"  Expenses  {fmt_money(s['expenses'])}",
            f"  Net       {fmt_money(s['net'])}",
        ]
    )


def render_trial_balance(journal: Journal, as_of: date | None = None) -> str:
    rows = journal.trial_balance(as_of)
    body = [(code, fmt_money(d) if d else "", fmt_money(c) if c else "") for code, d, c in rows]
    body.append(("TOTAL", fmt_money(sum(r[1] for r in rows)), fmt_money(sum(r[2] for r in rows))))
    return render_table(["account", "debit", "credit"], body)
