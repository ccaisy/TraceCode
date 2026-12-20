from textkit import slugify


def test_slug_lowercases():
    assert slugify("Hello World") == "hello-world"
    assert slugify("ÀÉÎ Õü") == "aei-ou"
