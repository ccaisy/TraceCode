"""Hidden tests for docs/SPEC.md."""

import io
from datetime import date
from pathlib import Path

import pytest

from ledger import Entry, Journal, Line
from ledger.budget import Budget
from ledger.cli import build_chart, run
from ledger.dates import fiscal_quarter
from ledger.errors import ImportFormatError, JournalError, LedgerError, MoneyError
from ledger.importer import dump_entries, parse_lines
from ledger.money import allocate
from ledger.recurring import Schedule
from ledger.report import render_csv
from ledger.stats import mode, weighted_mean

SAMPLE = str(Path(__file__).parent / "data" / "sample.csv")


def make_journal():
    j = Journal(build_chart())
    j.post(Entry("E0001", date(2026, 1, 2), "Opening", (Line("1100", debit=1000), Line("3000", credit=1000))))
    j.post(Entry("E0002", date(2026, 1, 5), "Rent", (Line("5100", debit=300), Line("1100", credit=300)), frozenset({"fixed"})))
    return j


def test_allocate_largest_remainder():
    assert allocate(100, [1, 1, 1]) == [34, 33, 33]
    assert allocate(10, [3, 1]) == [8, 2]       # 7.5 / 2.5 -> remainders tie, earlier share first
    assert allocate(1000, [50, 30, 20]) == [500, 300, 200]
    assert allocate(7, [0, 5, 5]) == [0, 4, 3]
    assert allocate(0, [1, 2]) == [0, 0]
    assert allocate(-100, [1, 1, 1]) == [-34, -33, -33]
    assert sum(allocate(12345, [7, 11, 13, 17])) == 12345


def test_allocate_validation():
    for weights in ([], [0, 0], [1, -1]):
        with pytest.raises(MoneyError):
            allocate(100, weights)


def test_fiscal_quarter():
    assert fiscal_quarter(date(2026, 2, 10)) == (2026, 1)
    assert fiscal_quarter(date(2026, 12, 31)) == (2026, 4)
    assert fiscal_quarter(date(2026, 4, 1), start_month=4) == (2027, 1)
    assert fiscal_quarter(date(2026, 3, 31), start_month=4) == (2026, 4)
    assert fiscal_quarter(date(2026, 10, 15), start_month=7) == (2027, 2)
    with pytest.raises(LedgerError):
        fiscal_quarter(date(2026, 1, 1), start_month=13)


def test_reverse():
    j = make_journal()
    r = j.reverse("E0002", date(2026, 1, 9))
    assert r.id == "E0003"
    assert r.memo == "Reversal of E0002: Rent"
    assert r.lines == (Line("5100", credit=300), Line("1100", debit=300))
    assert r.tags == frozenset({"fixed", "reversal"})
    assert j.balance_of("5100") == 0
    assert j.balance_of("1100") == 1000
    assert j.reverse("E0001", date(2026, 1, 10), new_id="R1").id == "R1"
    with pytest.raises(JournalError):
        j.reverse("E0002", date(2026, 1, 9))
    with pytest.raises(JournalError):
        j.reverse("nope", date(2026, 1, 9))


def test_budget_carry_over():
    j = make_journal()
    b = Budget()
    b.set("5100", 1000)
    b.set("5300", 500)
    nxt = b.carry_over(j)
    assert nxt.planned("5100") == 1000 + 700
    assert nxt.planned("5300") == 500 + 500
    b2 = Budget()
    b2.set("5100", 200)
    assert b2.carry_over(j).planned("5100") == 200  # overspent: nothing carried, no debt either
    assert b.planned("5100") == 1000


def test_render_csv():
    text = render_csv(["name", "note"], [["a", "x,y"], ['say "hi"', 3], ["multi\nline", ""]])
    assert text == 'name,note\na,"x,y"\n"say ""hi""",3\n"multi\nline",'


def test_dump_entries_round_trip():
    entries = list(parse_lines(open(SAMPLE, encoding="utf-8")))
    lines = dump_entries(entries)
    assert lines[1] == '2026-01-05,"Invoice 17, Acme",1200,4100,2500.00,invoice'
    assert lines[0] == "2026-01-02,Opening deposit,1100,3000,10000.00,"
    again = list(parse_lines(lines))
    assert [(e.date, e.memo, e.lines, e.tags) for e in again] == [(e.date, e.memo, e.lines, e.tags) for e in entries]
    multi = Entry("E9", date(2026, 1, 1), "x", (Line("1", debit=3), Line("2", credit=1), Line("3", credit=2)))
    with pytest.raises(ImportFormatError):
        dump_entries([multi])


def test_dump_entries_tags_sorted():
    e = Entry("E1", date(2026, 1, 1), "m", (Line("1", debit=5), Line("2", credit=5)), frozenset({"b", "a"}))
    assert dump_entries([e]) == ["2026-01-01,m,1,2,0.05,a;b"]


def test_stats_additions():
    assert weighted_mean([1, 2, 3], [1, 1, 2]) == 2.25
    with pytest.raises(LedgerError):
        weighted_mean([1, 2], [1])
    with pytest.raises(LedgerError):
        weighted_mean([1, 2], [0, 0])
    assert mode([3, 1, 3, 2, 1]) == 1
    assert mode(["b", "a", "b"]) == "b"
    with pytest.raises(LedgerError):
        mode([])


def test_schedule_to_entries():
    s = Schedule("Rent", date(2026, 1, 31), "month", 120_000, count=3)
    entries = s.to_entries("5100", "1100", date(2026, 12, 31), existing_ids=["E0004"])
    assert [e.id for e in entries] == ["E0005", "E0006", "E0007"]
    assert [e.date for e in entries] == [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31)]
    assert entries[0].memo == "Rent"
    assert entries[0].tags == frozenset({"recurring"})
    assert entries[0].lines == (Line("5100", debit=120_000), Line("1100", credit=120_000))
    assert len(s.to_entries("5100", "1100", date(2026, 2, 1))) == 1


def call(*argv):
    out = io.StringIO()
    return run(list(argv), out), out.getvalue()


def test_cli_export_and_tags():
    code, text = call("export", SAMPLE)
    assert code == 0
    assert text.splitlines()[2] == "2026-01-09,Rent January,5100,1100,1200.00,fixed"
    assert len(text.splitlines()) == 6
    code, text = call("tags", SAMPLE)
    assert code == 0
    assert text.splitlines() == ["fixed: 1", "invoice: 1", "travel: 1"]
    assert call("export", "/nonexistent.csv")[0] == 1
