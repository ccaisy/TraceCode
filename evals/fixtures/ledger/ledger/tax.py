"""Progressive bracket tax and VAT. Rates are expressed in basis points (1% = 100 bp)."""

from __future__ import annotations

from .errors import LedgerError
from .money import fmt_money

# (upper bound in cents or None for no limit, rate in basis points)
Brackets = list[tuple[int | None, int]]

DEFAULT_BRACKETS: Brackets = [(1_000_000, 1000), (4_000_000, 2000), (None, 3000)]


def validate_brackets(brackets: Brackets) -> None:
    last = 0
    for i, (upper, rate) in enumerate(brackets):
        if rate < 0:
            raise LedgerError("negative rate")
        if upper is None:
            if i != len(brackets) - 1:
                raise LedgerError("only the last bracket may be unbounded")
        elif upper <= last:
            raise LedgerError("bracket bounds must increase")
        else:
            last = upper
    if brackets and brackets[-1][0] is not None:
        raise LedgerError("the last bracket must be unbounded")


def bracket_tax(income: int, brackets: Brackets = DEFAULT_BRACKETS) -> int:
    """Marginal tax: each bracket's rate applies only to the part of income inside that bracket."""
    validate_brackets(brackets)
    tax = 0
    lower = 0
    for upper, rate in brackets:
        if income <= lower:
            break
        if upper is None or income <= upper:
            tax += (income - lower) * rate // 10_000
            break
        tax += (upper - lower) * rate // 10_000
        lower = upper
    return tax


def vat_of(gross: int, rate_bp: int) -> int:
    """The VAT contained in a gross (VAT-inclusive) amount, rounded half up."""
    return (gross * rate_bp * 2 + (10_000 + rate_bp)) // (2 * (10_000 + rate_bp))


def add_vat(net: int, rate_bp: int) -> int:
    return net + (net * rate_bp * 2 + 10_000) // 20_000


def effective_rate_bp(income: int, brackets: Brackets = DEFAULT_BRACKETS) -> int:
    if income <= 0:
        return 0
    return bracket_tax(income, brackets) * 10_000 // income


def tax_summary(income: int, brackets: Brackets = DEFAULT_BRACKETS) -> str:
    tax = bracket_tax(income, brackets)
    return f"income {fmt_money(income)}, tax {fmt_money(tax)}, effective {effective_rate_bp(income, brackets) / 100:.2f}%"
