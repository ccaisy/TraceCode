from datetime import date

from ledger.filters import describe, filter_entries, group_by_month, largest


def test_filter_by_account_amount_tag_text(journal):
    entries = journal.entries()
    assert [e.id for e in filter_entries(entries, account="5100")] == ["E0002"]
    assert [e.id for e in filter_entries(entries, min_cents=200_000)] == ["E0001", "E0003"]
    assert [e.id for e in filter_entries(entries, max_cents=120_000)] == ["E0002", "E0004"]
    assert [e.id for e in filter_entries(entries, tag="travel")] == ["E0004"]
    assert [e.id for e in filter_entries(entries, text="SALE")] == ["E0003"]


def test_filter_dates_are_inclusive(journal):
    entries = journal.entries()
    got = filter_entries(entries, start=date(2026, 1, 9), end=date(2026, 1, 20))
    assert [e.id for e in got] == ["E0002", "E0003"]


def test_group_and_largest(journal):
    groups = group_by_month(journal.entries())
    assert list(groups) == ["2026-01", "2026-02"]
    assert len(groups["2026-01"]) == 3
    assert [e.id for e in largest(journal.entries(), 2)] == ["E0001", "E0003"]
    assert describe(journal.entries()[3]) == "2026-02-03 E0004 Train $142.10"
