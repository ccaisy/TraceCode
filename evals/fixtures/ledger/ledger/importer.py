"""CSV import. Format: date,description,debit_account,credit_account,amount[,tags]

Lines starting with '#' and blank lines are ignored. Fields may be double-quoted and then may
contain commas; a doubled quote inside a quoted field stands for one quote character.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from .dates import parse_date
from .errors import ImportFormatError, LedgerError
from .ids import next_id
from .journal import Entry, Line
from .money import fmt_money, parse_money


def split_fields(line: str) -> list[str]:
    fields: list[str] = []
    current: list[str] = []
    in_quotes = False
    i = 0
    while i < len(line):
        ch = line[i]
        if in_quotes:
            if ch == '"':
                if line[i + 1 : i + 2] == '"':
                    current.append('"')
                    i += 1
                else:
                    in_quotes = False
            else:
                current.append(ch)
        elif ch == '"':
            in_quotes = True
        elif ch == ",":
            fields.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
        i += 1
    if in_quotes:
        raise ImportFormatError("unterminated quote")
    fields.append("".join(current).strip())
    return fields


def parse_row(line: str, entry_id: str) -> Entry:
    fields = split_fields(line)
    if len(fields) not in (5, 6):
        raise ImportFormatError(f"expected 5 or 6 fields, got {len(fields)}")
    when, memo, debit_acct, credit_acct, amount_text = fields[:5]
    cents = parse_money(amount_text)
    if cents <= 0:
        raise ImportFormatError(f"amount must be positive, got {fmt_money(cents)}")
    tags = frozenset(t for t in (fields[5].split(";") if len(fields) == 6 else []) if t)
    return Entry(
        id=entry_id,
        date=parse_date(when),
        memo=memo,
        lines=(Line(debit_acct, debit=cents), Line(credit_acct, credit=cents)),
        tags=tags,
    )


def parse_lines(lines: Iterable[str], existing_ids: Iterable[str] = ()) -> Iterator[Entry]:
    """Yield one entry per data line; errors carry the 1-based line number."""
    ids = set(existing_ids)
    for line_no, line in enumerate(lines, start=1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        entry_id = next_id("E", ids)
        try:
            entry = parse_row(text, entry_id)
        except ImportFormatError as e:
            raise ImportFormatError(str(e), line_no) from e
        except LedgerError as e:
            raise ImportFormatError(str(e), line_no) from e
        ids.add(entry_id)
        yield entry
