from shop.report import format_price


def test_currency_parameter():
    assert format_price(1234, currency="€") == "€12.34"
    assert format_price(5, currency="£") == "£0.05"


def test_default_currency_is_dollar():
    assert format_price(1234) == "$12.34"
