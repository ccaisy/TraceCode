"""Date parsing and calendar arithmetic."""

from __future__ import annotations

import calendar
from datetime import date, timedelta

from .errors import DateError


def parse_date(text: str) -> date:
    """Accept 'YYYY-MM-DD' and 'DD/MM/YYYY'."""
    raw = text.strip()
    try:
        if "-" in raw:
            y, m, d = raw.split("-")
        elif "/" in raw:
            d, m, y = raw.split("/")
        else:
            raise ValueError(raw)
        return date(int(y), int(m), int(d))
    except ValueError as e:
        raise DateError(f"not a date: {text!r}") from e


def days_in_month(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def month_range(year: int, month: int) -> tuple[date, date]:
    """First and last day of the month."""
    return date(year, month, 1), date(year, month, days_in_month(year, month))


def add_months(d: date, months: int) -> date:
    """Move by whole months; clamp the day to the length of the target month (Jan 31 + 1 -> Feb 28/29)."""
    index = d.year * 12 + (d.month - 1) + months
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(d.day, days_in_month(year, month)))


def is_business_day(d: date) -> bool:
    return d.weekday() < 5


def business_days_between(start: date, end: date) -> int:
    """Number of business days (Mon-Fri) in [start, end), i.e. start included, end excluded."""
    if end < start:
        raise DateError("end before start")
    count = 0
    day = start
    while day < end:
        if is_business_day(day):
            count += 1
        day += timedelta(days=1)
    return count


def next_business_day(d: date) -> date:
    d += timedelta(days=1)
    while not is_business_day(d):
        d += timedelta(days=1)
    return d


def quarter_of(d: date) -> int:
    return (d.month - 1) // 3 + 1


def same_month(a: date, b: date) -> bool:
    return (a.year, a.month) == (b.year, b.month)


def iso_week_label(d: date) -> str:
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"
