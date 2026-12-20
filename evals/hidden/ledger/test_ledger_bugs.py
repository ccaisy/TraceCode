"""Hidden regression tests for the planted ledger bugs (one or more asserts per bug)."""

from datetime import date

from ledger import Entry, Journal, Line
from ledger.accounts import Account, Chart
from ledger.dates import add_months, business_days_between
from ledger.errors import JournalError
from ledger.filters import filter_entries
from ledger.ids import slugify
from ledger.importer import split_fields
from ledger.money import split_evenly
from ledger.rates import RateTable
from ledger.report import render_table
from ledger.stats import percentile
from ledger.tax import bracket_tax


def test_split_evenly_order():
    assert split_evenly(7, 5) == [2, 2, 1, 1, 1]
    assert split_evenly(-10, 3) == [-3, -3, -4]
    assert split_evenly(0, 3) == [0, 0, 0]


def test_add_months():
    assert add_months(date(2026, 5, 31), 1) == date(2026, 6, 30)
    assert add_months(date(2026, 8, 29), 6) == date(2027, 2, 28)
    assert add_months(date(2026, 1, 30), 13) == date(2027, 2, 28)
    assert add_months(date(2026, 7, 31), -5) == date(2026, 2, 28)


def test_business_days():
    assert business_days_between(date(2026, 3, 9), date(2026, 3, 16)) == 5
    assert business_days_between(date(2026, 3, 7), date(2026, 3, 9)) == 0
    assert business_days_between(date(2026, 3, 2), date(2026, 3, 6)) == 4


def test_rates_round_half_up():
    t = RateTable()
    t.set_rate("EUR", "1.5")
    assert t.convert(3, "EUR", "USD") == 5  # 4.5
    assert t.convert(1, "EUR", "USD") == 2  # 1.5
    assert t.convert(7, "USD", "EUR") == 5  # 4.666..
    assert t.convert(-3, "EUR", "USD") == -5


def test_journal_rejects_both_directions_of_imbalance():
    chart = Chart()
    chart.add(Account("A", "Cash", "asset"))
    chart.add(Account("B", "Sales", "income"))
    j = Journal(chart)
    for i, (d, c) in enumerate([(10, 9), (9, 10)]):
        try:
            j.post(Entry(f"X{i}", date(2026, 1, 1), "bad", (Line("A", debit=d), Line("B", credit=c))))
        except JournalError:
            continue
        raise AssertionError("unbalanced entry accepted")
    j.post(Entry("X9", date(2026, 1, 1), "ok", (Line("A", debit=9), Line("B", credit=9))))
    assert len(j) == 1


def test_bracket_tax():
    brackets = [(100_000, 1000), (300_000, 2000), (None, 5000)]
    assert bracket_tax(250_000, brackets) == 10_000 + 30_000
    assert bracket_tax(400_000, brackets) == 10_000 + 40_000 + 50_000
    assert bracket_tax(100_000, brackets) == 10_000


def test_percentile():
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([1, 2, 3, 4], 75) == 3.25
    assert percentile([5, 1, 9, 3, 7], 10) == 1.8
    assert percentile([3, 1], 100) == 3


def test_split_fields_doubled_quotes():
    assert split_fields('"a ""b"" c",d') == ['a "b" c', "d"]
    assert split_fields('""""') == ['"']
    assert split_fields('x,"a,b",y,"""q"""') == ["x", "a,b", "y", '"q"']


def test_filter_end_inclusive():
    from ledger.cli import build_chart

    j = Journal(build_chart())
    for n, day in enumerate((1, 15, 31), start=1):
        j.post(Entry(f"E{n}", date(2026, 1, day), "m", (Line("1100", debit=5), Line("4100", credit=5))))
    got = filter_entries(j.entries(), start=date(2026, 1, 15), end=date(2026, 1, 31))
    assert [e.id for e in got] == ["E2", "E3"]
    assert [e.id for e in filter_entries(j.entries(), end=date(2026, 1, 1))] == ["E1"]


def test_slugify_edges():
    assert slugify("--Hello, World--") == "hello-world"
    assert slugify("  A  ") == "a"
    assert slugify("Ünïcode ünder") == "unicode-under"


def test_render_table_header_width():
    out = render_table(["a", "bbbbbb"], [["xx", 5], ["y", 77]]).splitlines()
    assert out == ["a   bbbbbb", "--  ------", "xx       5", "y       77"]
