from textkit import slugify


def test_slug_basic():
    assert slugify("Hello, World!") == "hello-world"


def test_slug_accents():
    assert slugify("Héllo Wörld") == "hello-world"


def test_slug_max_length():
    assert slugify("a" * 10 + " b", max_length=11) == "aaaaaaaaaa"
