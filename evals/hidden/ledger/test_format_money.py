"""Hidden tests for the fmt_money -> format_money migration."""

import re
from pathlib import Path

import pytest

import ledger.money as money
from ledger.accounts import Account, Chart
from ledger.money import format_money
from ledger.rates import RateTable

ROOT = Path(__file__).parent


def test_format_money():
    assert format_money(123450) == "$1,234.50"
    assert format_money(-5) == "-$0.05"
    assert format_money(1000, currency="EUR") == "€10.00"
    assert format_money(1000, currency="GBP") == "£10.00"
    assert format_money(1000, currency="USD") == "$10.00"
    assert format_money(1234567, currency="JPY") == "JPY 12,345.67"
    assert format_money(-250, currency="EUR") == "-€2.50"


def test_currency_is_keyword_only():
    with pytest.raises(TypeError):
        format_money(100, "EUR")
    with pytest.raises(TypeError):
        format_money(100, symbol="$")


def test_old_name_is_gone():
    assert not hasattr(money, "fmt_money")
    hits = []
    for folder in ("ledger", "tests"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if re.search(r"\bfmt_money\b", text) or re.search(r"\bsymbol\s*=", text):
                hits.append(str(path.relative_to(ROOT)))
    assert hits == [], f"old API still referenced in {hits}"


def test_callers_still_work():
    t = RateTable()
    t.set_rate("EUR", "1.10")
    assert t.quote(1000, "EUR", "USD") == "€10.00 = $11.00"
    assert t.quote(1000, "USD", "EUR") == "$10.00 = €9.09"
    chart = Chart()
    chart.add(Account("1100", "Cash", "asset"))
    assert chart.label("1100", -1250) == "1100 Cash: -$12.50"
