"""Identifier case conversion."""

import re

_BOUNDARY = re.compile(r"[\s_\-]+|(?<=[a-z0-9])(?=[A-Z])")


def split_words(text: str) -> list[str]:
    """Split an identifier or phrase into lower-case words."""
    return [w.lower() for w in _BOUNDARY.split(text.strip()) if w]


def to_snake(text: str) -> str:
    return "_".join(split_words(text))


def to_kebab(text: str) -> str:
    return "-".join(split_words(text))


def to_camel(text: str) -> str:
    words = split_words(text)
    if not words:
        return ""
    return words[0] + "".join(w.capitalize() for w in words[1:])


def to_pascal(text: str) -> str:
    return "".join(w.capitalize() for w in split_words(text))
