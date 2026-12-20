from datetime import date

import pytest

from ledger.dates import (
    add_months, business_days_between, days_in_month, iso_week_label, month_range, next_business_day, parse_date,
    quarter_of,
)
from ledger.errors import DateError


def test_parse_date_formats():
    assert parse_date("2026-03-04") == date(2026, 3, 4)
    assert parse_date("04/03/2026") == date(2026, 3, 4)
    with pytest.raises(DateError):
        parse_date("2026-13-01")
    with pytest.raises(DateError):
        parse_date("yesterday")


def test_month_range():
    assert month_range(2024, 2) == (date(2024, 2, 1), date(2024, 2, 29))
    assert days_in_month(2026, 2) == 28


def test_add_months_clamps_to_month_end():
    assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert add_months(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert add_months(date(2026, 1, 31), 2) == date(2026, 3, 31)
    assert add_months(date(2026, 11, 15), 3) == date(2027, 2, 15)
    assert add_months(date(2026, 3, 15), -4) == date(2025, 11, 15)


def test_business_days_between_excludes_end():
    # Mon 2026-03-02 .. Mon 2026-03-09: five business days, the end Monday is not counted
    assert business_days_between(date(2026, 3, 2), date(2026, 3, 9)) == 5
    assert business_days_between(date(2026, 3, 2), date(2026, 3, 2)) == 0
    assert business_days_between(date(2026, 3, 6), date(2026, 3, 9)) == 1
    with pytest.raises(DateError):
        business_days_between(date(2026, 3, 9), date(2026, 3, 2))


def test_next_business_day():
    assert next_business_day(date(2026, 3, 6)) == date(2026, 3, 9)
    assert next_business_day(date(2026, 3, 3)) == date(2026, 3, 4)


def test_quarter_and_week_labels():
    assert [quarter_of(date(2026, m, 1)) for m in (1, 3, 4, 9, 10, 12)] == [1, 1, 2, 3, 4, 4]
    assert iso_week_label(date(2026, 1, 1)) == "2026-W01"
