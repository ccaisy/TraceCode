"""Command line front end: `python -m ledger.cli <command> FILE`.

Commands: balance, trial, income, check. Files are in the importer's CSV format; the chart of accounts
is built in (see DEFAULT_CHART).
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from datetime import date

from .accounts import Account, Chart
from .dates import parse_date
from .errors import LedgerError
from .importer import parse_lines
from .journal import Journal
from .money import fmt_money
from .report import render_income_statement, render_trial_balance

DEFAULT_CHART = [
    Account("1000", "Assets", "asset"),
    Account("1100", "Cash", "asset", "1000"),
    Account("1200", "Receivables", "asset", "1000"),
    Account("2000", "Liabilities", "liability"),
    Account("2100", "Payables", "liability", "2000"),
    Account("3000", "Equity", "equity"),
    Account("4000", "Income", "income"),
    Account("4100", "Sales", "income", "4000"),
    Account("5000", "Expenses", "expense"),
    Account("5100", "Rent", "expense", "5000"),
    Account("5200", "Supplies", "expense", "5000"),
    Account("5300", "Travel", "expense", "5000"),
]


def build_chart() -> Chart:
    chart = Chart()
    for account in DEFAULT_CHART:
        chart.add(account)
    return chart


def load_journal(path: str) -> Journal:
    journal = Journal(build_chart())
    with open(path, encoding="utf-8") as fh:
        for entry in parse_lines(fh):
            journal.post(entry)
    return journal


def run(argv: Sequence[str], out=sys.stdout) -> int:
    if len(argv) < 2:
        print("usage: ledger.cli balance|trial|income|check FILE [ACCOUNT|START END]", file=out)
        return 2
    command, path, *rest = argv
    try:
        journal = load_journal(path)
        if command == "balance":
            code = rest[0] if rest else "1000"
            print(f"{journal.chart.describe(code)}: {fmt_money(journal.balance_of(code))}", file=out)
        elif command == "trial":
            print(render_trial_balance(journal), file=out)
        elif command == "income":
            start, end = (parse_date(rest[0]), parse_date(rest[1])) if len(rest) == 2 else (date.min, date.max)
            print(render_income_statement(journal, start, end), file=out)
        elif command == "check":
            print("balanced" if journal.is_balanced() else "NOT balanced", file=out)
        else:
            print(f"unknown command {command!r}", file=out)
            return 2
    except (LedgerError, OSError) as e:
        print(f"error: {e}", file=out)
        return 1
    return 0


def main() -> None:
    raise SystemExit(run(sys.argv[1:]))


if __name__ == "__main__":
    main()
