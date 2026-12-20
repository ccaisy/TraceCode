import pytest

from ledger.errors import ImportFormatError
from ledger.importer import parse_lines, parse_row, split_fields


def test_split_fields_plain_and_quoted():
    assert split_fields("a, b ,c") == ["a", "b", "c"]
    assert split_fields('2026-01-05,"Invoice 17, Acme",1200') == ["2026-01-05", "Invoice 17, Acme", "1200"]
    assert split_fields('x,"say ""hi"", ok",y') == ["x", 'say "hi", ok', "y"]
    assert split_fields("a,,c") == ["a", "", "c"]


def test_split_fields_unterminated_quote():
    with pytest.raises(ImportFormatError):
        split_fields('a,"oops')


def test_parse_row():
    e = parse_row('2026-01-05,"Invoice 17, Acme",1200,4100,"2,500.00",invoice;big', "E0007")
    assert e.id == "E0007"
    assert e.memo == "Invoice 17, Acme"
    assert e.amount == 250_000
    assert e.tags == frozenset({"invoice", "big"})
    assert e.lines[0].account == "1200" and e.lines[1].account == "4100"


def test_parse_row_rejects_bad_amounts_and_field_counts():
    with pytest.raises(ImportFormatError):
        parse_row("2026-01-05,x,1,2,0.00", "E1")
    with pytest.raises(ImportFormatError):
        parse_row("2026-01-05,x,1,2", "E1")


def test_parse_lines_numbers_ids_and_reports_line_numbers():
    text = ["# header", "", "2026-01-02,a,1100,3000,10", "2026-01-03,b,1100,3000,20"]
    entries = list(parse_lines(text))
    assert [e.id for e in entries] == ["E0001", "E0002"]
    with pytest.raises(ImportFormatError, match="line 3"):
        list(parse_lines(["# h", "", "2026-01-02,a,1100,3000,abc"]))
