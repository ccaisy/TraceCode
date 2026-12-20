import pytest

from ledger.accounts import Account, Chart
from ledger.errors import AccountError


def test_default_chart(chart):
    assert len(chart) == 12
    assert chart.path("5300") == ["5000", "5300"]
    assert chart.descendants("5000") == ["5100", "5200", "5300"]
    assert [a.code for a in chart.children("1000")] == ["1100", "1200"]
    assert chart.describe("1100") == "1100 Cash [asset]"


def test_duplicate_and_type_mismatch(chart):
    with pytest.raises(AccountError):
        chart.add(Account("1100", "Again", "asset"))
    with pytest.raises(AccountError):
        chart.add(Account("1300", "Odd", "expense", "1000"))
    with pytest.raises(AccountError):
        chart.add(Account("9", "Orphan", "asset", "nope"))


def test_account_validation():
    with pytest.raises(AccountError):
        Account("A 1", "Bad code", "asset")
    with pytest.raises(AccountError):
        Account("A1", "Bad type", "wealth")
    assert Account("A1", "Cash", "asset").debit_normal
    assert not Account("L1", "Loan", "liability").debit_normal


def test_of_type(chart):
    assert [a.code for a in chart.of_type("income")] == ["4000", "4100"]
    assert isinstance(chart, Chart)


def test_label(chart):
    assert chart.label("1100", 1250) == "1100 Cash: $12.50"
    assert chart.label("5100", -99) == "5100 Rent: -$0.99"
