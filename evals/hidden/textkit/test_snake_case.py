import textkit
from textkit import snake_case
from textkit.case import snake_case as direct
from textkit.cli import COMMANDS


def test_snake_case():
    assert snake_case("Hello World") == "hello_world"
    assert direct is snake_case
    assert COMMANDS["snake"] is snake_case
    assert "snake_case" in textkit.__all__
    assert not hasattr(textkit, "to_snake")
