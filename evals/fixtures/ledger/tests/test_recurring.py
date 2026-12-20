from datetime import date

import pytest

from ledger.errors import LedgerError
from ledger.recurring import Schedule, shift_to_business_day


def test_monthly_keeps_day_where_possible():
    s = Schedule("rent", date(2026, 1, 31), "month", 120_000)
    assert s.due_dates(date(2026, 4, 30)) == [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)]


def test_weekly_and_count():
    s = Schedule("gym", date(2026, 3, 2), "week", 2_000, count=3)
    assert s.due_dates(date(2026, 12, 31)) == [date(2026, 3, 2), date(2026, 3, 9), date(2026, 3, 16)]
    assert s.next_due(date(2026, 3, 9)) == date(2026, 3, 16)
    assert s.next_due(date(2026, 3, 16)) is None
    assert s.total_until(date(2026, 3, 10)) == 4_000


def test_describe_and_validation():
    assert Schedule("rent", date(2026, 1, 1), "month", 120_000).describe() == "rent: $1,200.00 every month from 2026-01-01"
    with pytest.raises(LedgerError):
        Schedule("x", date(2026, 1, 1), "day", 1)
    with pytest.raises(LedgerError):
        Schedule("x", date(2026, 1, 1), "week", 0)


def test_shift_to_business_day():
    assert shift_to_business_day(date(2026, 3, 7)) == date(2026, 3, 9)
    assert shift_to_business_day(date(2026, 3, 6)) == date(2026, 3, 6)
