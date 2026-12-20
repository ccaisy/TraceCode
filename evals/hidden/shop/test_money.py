from shop import Order, OrderLine, Product
from shop.money import format_cents
from shop.receipt import render_receipt
from shop.report import format_price


def test_format_cents():
    assert format_cents(1234) == "$12.34"
    assert format_cents(5) == "$0.05"
    assert format_cents(100000) == "$1000.00"


def test_callers_still_work():
    assert format_price(1234) == "$12.34"
    catalog = {"PEN": Product("PEN", "Pen", 150)}
    assert render_receipt(Order("o1", [OrderLine("PEN", 2)]), catalog).endswith("$3.24")
