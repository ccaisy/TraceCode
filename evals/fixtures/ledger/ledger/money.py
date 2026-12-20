"""Amounts are integer cents. Floats are never used for money."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from .errors import MoneyError

SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP"}


def to_cents(value: str | int | Decimal) -> int:
    """Convert a dollar amount (str, int or Decimal) to integer cents, rounding half up."""
    try:
        dec = Decimal(str(value).strip())
    except InvalidOperation as e:
        raise MoneyError(f"not an amount: {value!r}") from e
    if not dec.is_finite():
        raise MoneyError(f"not an amount: {value!r}")
    return int((dec * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def parse_money(text: str) -> int:
    """Parse '$1,234.50', '(12.00)', '-3', '€7.5' into cents. Parentheses mean negative."""
    raw = text.strip()
    if not raw:
        raise MoneyError("empty amount")
    negative = False
    if raw.startswith("(") and raw.endswith(")"):
        negative, raw = True, raw[1:-1].strip()
    if raw.startswith("-"):
        negative, raw = not negative, raw[1:].strip()
    if raw and raw[0] in SYMBOLS:
        raw = raw[1:].strip()
    raw = raw.replace(",", "")
    cents = to_cents(raw)
    return -cents if negative else cents


def fmt_money(cents: int, symbol: str = "$") -> str:
    """Format cents as '$1,234.50'; negative amounts as '-$1,234.50'."""
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    return f"{sign}{symbol}{whole:,}.{frac:02d}"


def split_evenly(cents: int, parts: int) -> list[int]:
    """Split an amount into `parts` shares that sum to the total.

    Shares differ by at most one cent; the extra cents go to the first shares.
    """
    if parts <= 0:
        raise MoneyError("parts must be positive")
    base, extra = divmod(cents, parts)
    return [base + 1 if i < extra else base for i in range(parts)]


def allocate_pct(cents: int, percentages: list[int]) -> list[int]:
    """Split by whole-number percentages that must add up to 100; rounding remainder goes to the last share."""
    if sum(percentages) != 100:
        raise MoneyError("percentages must add up to 100")
    shares = [cents * p // 100 for p in percentages]
    shares[-1] += cents - sum(shares)
    return shares


def sum_cents(values) -> int:
    total = 0
    for v in values:
        if not isinstance(v, int) or isinstance(v, bool):
            raise MoneyError(f"cents must be int, got {v!r}")
        total += v
    return total
