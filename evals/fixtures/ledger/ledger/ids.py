"""Slugs and sequential identifiers."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

_NON_WORD = re.compile(r"[^a-z0-9]+")


def slugify(text: str) -> str:
    """'Café  Münch!' -> 'cafe-munch'."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return _NON_WORD.sub("-", ascii_text.lower()).strip("-")


def next_id(prefix: str, existing: Iterable[str]) -> str:
    """Next id 'E0001', 'E0002', ... after the highest used one with this prefix."""
    highest = 0
    for ident in existing:
        if ident.startswith(prefix) and ident[len(prefix) :].isdigit():
            highest = max(highest, int(ident[len(prefix) :]))
    return f"{prefix}{highest + 1:04d}"


def is_valid_id(ident: str, prefix: str) -> bool:
    return ident.startswith(prefix) and ident[len(prefix) :].isdigit() and len(ident) > len(prefix)
