from decimal import Decimal

import pytest

from ledger.errors import RateError
from ledger.rates import RateTable


@pytest.fixture
def table():
    t = RateTable()
    t.set_rate("EUR", "1.10")
    t.set_rate("gbp", "1.25")
    t.set_rate("JPY", "0.0067")
    return t


def test_currencies(table):
    assert table.currencies() == ["EUR", "GBP", "JPY", "USD"]


def test_cross_rate(table):
    assert table.cross_rate("EUR", "USD") == Decimal("1.10")
    assert table.cross_rate("EUR", "GBP") == Decimal("1.10") / Decimal("1.25")


def test_convert_rounds_half_up(table):
    assert table.convert(1000, "EUR", "USD") == 1100
    assert table.convert(1, "EUR", "USD") == 1      # 1.10 -> 1
    assert table.convert(5, "EUR", "USD") == 6      # 5.50 -> 6
    assert table.convert(15000, "JPY", "USD") == 101  # 100.5 -> 101
    assert table.convert(-5, "EUR", "USD") == -6


def test_convert_all(table):
    assert table.convert_all({"EUR": 1000, "GBP": 1000, "USD": 50}, "USD") == 1100 + 1250 + 50


def test_errors(table):
    with pytest.raises(RateError):
        table.rate("CHF")
    with pytest.raises(RateError):
        table.set_rate("USD", "2")
    with pytest.raises(RateError):
        table.set_rate("XXX", "0")


def test_quote(table):
    assert table.quote(1000, "EUR", "USD") == "€10.00 = $11.00"
    assert table.quote(10000, "JPY", "usd") == "JPY 100.00 = $0.67"
