import pytest

from textkit import wrap_text


def test_wrap_simple():
    assert wrap_text("the quick brown fox", width=10) == ["the quick", "brown fox"]


def test_wrap_long_word():
    assert wrap_text("abcdefghij xy", width=4) == ["abcd", "efgh", "ij", "xy"]


def test_wrap_rejects_zero_width():
    with pytest.raises(ValueError):
        wrap_text("x", width=0)
