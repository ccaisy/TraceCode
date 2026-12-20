from ledger.ids import is_valid_id, next_id, slugify


def test_slugify():
    assert slugify("Hello World") == "hello-world"
    assert slugify("  Café -- Münch!  ") == "cafe-munch"
    assert slugify("!!!") == ""


def test_next_id():
    assert next_id("E", []) == "E0001"
    assert next_id("E", ["E0001", "E0009", "X0100", "Eabc"]) == "E0010"


def test_is_valid_id():
    assert is_valid_id("E0003", "E")
    assert not is_valid_id("E", "E")
    assert not is_valid_id("X0003", "E")
