from textkit import word_count
from textkit.count import word_count as direct


def test_word_count():
    assert word_count("") == 0
    assert word_count("one") == 1
    assert word_count("  a  b\nc\t d ") == 4
    assert direct is word_count
