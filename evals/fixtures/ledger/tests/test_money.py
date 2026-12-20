import pytest

from ledger.errors import MoneyError
from ledger.money import allocate_pct, fmt_money, parse_money, split_evenly, sum_cents, to_cents


def test_to_cents():
    assert to_cents("12.34") == 1234
    assert to_cents(5) == 500
    assert to_cents("0.005") == 1
    assert to_cents("-0.005") == -1


def test_to_cents_rejects_garbage():
    with pytest.raises(MoneyError):
        to_cents("twelve")
    with pytest.raises(MoneyError):
        to_cents("NaN")


def test_parse_money_variants():
    assert parse_money("$1,234.50") == 123450
    assert parse_money("(12.00)") == -1200
    assert parse_money("-3") == -300
    assert parse_money("€7.5") == 750
    with pytest.raises(MoneyError):
        parse_money("  ")


def test_fmt_money():
    assert fmt_money(123450) == "$1,234.50"
    assert fmt_money(-123450) == "-$1,234.50"
    assert fmt_money(5, "€") == "€0.05"


def test_split_evenly_gives_extra_cents_to_first_shares():
    assert split_evenly(100, 3) == [34, 33, 33]
    assert split_evenly(10, 4) == [3, 3, 2, 2]
    assert sum(split_evenly(1001, 7)) == 1001


def test_split_evenly_validates():
    with pytest.raises(MoneyError):
        split_evenly(100, 0)


def test_allocate_pct():
    assert allocate_pct(1001, [50, 30, 20]) == [500, 300, 201]
    with pytest.raises(MoneyError):
        allocate_pct(100, [50, 30])


def test_sum_cents_rejects_floats():
    assert sum_cents([1, 2, 3]) == 6
    with pytest.raises(MoneyError):
        sum_cents([1, 2.5])
