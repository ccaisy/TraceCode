from textkit import to_camel, to_kebab, to_pascal, to_snake


def test_snake():
    assert to_snake("Hello World") == "hello_world"
    assert to_snake("parseHTTPResponse") == "parse_httpresponse"


def test_kebab():
    assert to_kebab("hello_world") == "hello-world"


def test_camel():
    assert to_camel("hello_world") == "helloWorld"
    assert to_camel("") == ""


def test_pascal():
    assert to_pascal("hello world") == "HelloWorld"
