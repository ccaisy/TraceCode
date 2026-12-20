import pytest

from ledger.errors import LedgerError
from ledger.tax import add_vat, bracket_tax, effective_rate_bp, tax_summary, vat_of

B = [(1_000_000, 1000), (4_000_000, 2000), (None, 3000)]


def test_bracket_tax_is_marginal():
    assert bracket_tax(0, B) == 0
    assert bracket_tax(500_000, B) == 50_000
    assert bracket_tax(1_000_000, B) == 100_000
    assert bracket_tax(2_000_000, B) == 100_000 + 200_000
    assert bracket_tax(5_000_000, B) == 100_000 + 600_000 + 300_000


def test_default_brackets():
    assert bracket_tax(1_500_000) == 100_000 + 100_000


def test_invalid_brackets():
    with pytest.raises(LedgerError):
        bracket_tax(100, [(100, 10)])
    with pytest.raises(LedgerError):
        bracket_tax(100, [(200, 10), (100, 20), (None, 30)])


def test_vat():
    assert vat_of(12_000, 2000) == 2000
    assert add_vat(10_000, 2000) == 12_000
    assert add_vat(1, 2000) == 1  # 1.2 -> 1


def test_effective_rate_and_summary():
    assert effective_rate_bp(2_000_000, B) == 1500
    assert effective_rate_bp(0, B) == 0
    assert tax_summary(2_000_000, B) == "income $20,000.00, tax $3,000.00, effective 15.00%"
