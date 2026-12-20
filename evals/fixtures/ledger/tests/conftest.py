from datetime import date

import pytest

from ledger import Chart, Entry, Journal, Line
from ledger.cli import build_chart


@pytest.fixture
def chart() -> Chart:
    return build_chart()


@pytest.fixture
def journal(chart) -> Journal:
    j = Journal(chart)
    j.post(Entry("E0001", date(2026, 1, 2), "Opening", (Line("1100", debit=1_000_000), Line("3000", credit=1_000_000))))
    j.post(Entry("E0002", date(2026, 1, 9), "Rent", (Line("5100", debit=120_000), Line("1100", credit=120_000)),
                 frozenset({"fixed"})))
    j.post(Entry("E0003", date(2026, 1, 20), "Sale", (Line("1100", debit=250_000), Line("4100", credit=250_000))))
    j.post(Entry("E0004", date(2026, 2, 3), "Train", (Line("5300", debit=14_210), Line("1100", credit=14_210)),
                 frozenset({"travel"})))
    return j
