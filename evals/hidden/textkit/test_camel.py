from textkit import to_camel, to_pascal


def test_to_camel():
    assert to_camel("hello_world") == "helloWorld"
    assert to_camel("Hello World Again") == "helloWorldAgain"
    assert to_camel("single") == "single"
    assert to_camel("") == ""


def test_to_pascal_unchanged():
    assert to_pascal("hello_world") == "HelloWorld"
