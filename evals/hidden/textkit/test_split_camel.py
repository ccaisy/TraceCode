from textkit import to_camel as pkg_camel
from textkit.camel import to_camel, to_pascal
from textkit.case import to_camel as old_camel
from textkit.case import to_pascal as old_pascal


def test_functions_live_in_camel_module():
    assert to_camel.__module__ == "textkit.camel"
    assert to_pascal.__module__ == "textkit.camel"


def test_old_imports_still_work():
    assert old_camel is to_camel
    assert old_pascal is to_pascal
    assert pkg_camel is to_camel
    assert to_camel("hello_world") == "helloWorld"
    assert to_pascal("hello world") == "HelloWorld"
