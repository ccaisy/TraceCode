from datetime import date

import pytest

from ledger.budget import Budget
from ledger.errors import LedgerError


def test_variances(journal):
    b = Budget()
    b.set("5100", 100_000)
    b.set("5300", 50_000)
    rent, travel = b.variances(journal)
    assert (rent.actual, rent.remaining, rent.used_pct, rent.over) == (120_000, -20_000, 120, True)
    assert (travel.actual, travel.remaining, travel.used_pct, travel.over) == (14_210, 35_790, 28, False)
    assert [v.account for v in b.overspent(journal)] == ["5100"]
    assert b.overspent(journal, date(2026, 1, 1)) == []


def test_report_and_scale(journal):
    b = Budget()
    b.set("5300", 50_000)
    assert b.report(journal) == "5300: planned $500.00, spent $142.10, left $357.90 (28%) ok"
    assert b.scale(50).planned("5300") == 25_000
    assert b.scale(33).planned("5300") == 16_500
    assert b.total() == 50_000


def test_negative_budget_rejected():
    with pytest.raises(LedgerError):
        Budget().set("5100", -1)
