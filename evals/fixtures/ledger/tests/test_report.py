from datetime import date

from ledger.report import income_statement, render_income_statement, render_table, render_trial_balance


def test_render_table_alignment():
    text = render_table(["name", "qty"], [["apple", 3], ["fig", 12]])
    assert text.splitlines() == [
        "name   qty",
        "-----  ---",
        "apple    3",
        "fig     12",
    ]


def test_render_table_header_wider_than_cells():
    text = render_table(["account", "n"], [["a", 1]])
    assert text.splitlines() == ["account  n", "-------  -", "a        1"]


def test_income_statement_is_inclusive(journal):
    s = income_statement(journal, date(2026, 1, 1), date(2026, 1, 20))
    assert s == {"income": 250_000, "expenses": 120_000, "net": 130_000}
    assert income_statement(journal, date(2026, 1, 1), date(2026, 2, 3))["expenses"] == 134_210
    assert render_income_statement(journal, date(2026, 1, 1), date(2026, 1, 20)).splitlines()[-1] == "  Net       $1,300.00"


def test_trial_balance_rendering(journal):
    lines = render_trial_balance(journal).splitlines()
    assert lines[0].startswith("account")
    assert lines[-1].startswith("TOTAL")
    assert "$11,157.90" in lines[2]
