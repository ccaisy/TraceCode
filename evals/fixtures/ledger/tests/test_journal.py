from datetime import date

import pytest

from ledger import Entry, Line
from ledger.errors import AccountError, JournalError


def test_balances(journal):
    assert journal.balance_of("1100") == 1_000_000 - 120_000 + 250_000 - 14_210
    assert journal.balance_of("1000") == journal.balance_of("1100")
    assert journal.balance_of("1000", include_children=False) == 0
    assert journal.balance_of("3000") == 1_000_000
    assert journal.balance_of("5000") == 134_210


def test_balance_as_of(journal):
    assert journal.balance_of("1100", date(2026, 1, 9)) == 880_000


def test_post_rejects_unbalanced_entries(journal):
    bad = Entry("E9", date(2026, 3, 1), "Oops", (Line("1100", debit=500), Line("4100", credit=400)))
    with pytest.raises(JournalError, match="not balanced"):
        journal.post(bad)
    worse = Entry("E8", date(2026, 3, 1), "Oops", (Line("1100", debit=400), Line("4100", credit=500)))
    with pytest.raises(JournalError, match="not balanced"):
        journal.post(worse)
    assert len(journal) == 4


def test_post_rejects_duplicates_unknown_accounts_and_short_entries(journal):
    two = (Line("1100", debit=5), Line("4100", credit=5))
    with pytest.raises(JournalError):
        journal.post(Entry("E0001", date(2026, 3, 1), "dup", two))
    with pytest.raises(AccountError):
        journal.post(Entry("E7", date(2026, 3, 1), "x", (Line("1100", debit=5), Line("9999", credit=5))))
    with pytest.raises(JournalError):
        journal.post(Entry("E6", date(2026, 3, 1), "x", (Line("1100", debit=5),)))


def test_line_validation():
    with pytest.raises(JournalError):
        Line("1100")
    with pytest.raises(JournalError):
        Line("1100", debit=1, credit=1)
    with pytest.raises(JournalError):
        Line("1100", debit=-1)


def test_trial_balance(journal):
    rows = journal.trial_balance()
    assert rows[0] == ("1100", 1_115_790, 0)
    assert ("3000", 0, 1_000_000) in rows
    assert journal.is_balanced()
    assert journal.by_tag("fixed")[0].id == "E0002"
