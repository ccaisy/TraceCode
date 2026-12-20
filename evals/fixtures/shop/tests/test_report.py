from shop import Order, OrderLine, Product
from shop.receipt import render_receipt
from shop.report import format_price, sales_report

CATALOG = {"PEN": Product("PEN", "Pen", 150), "BAG": Product("BAG", "Bag", 4500)}


def test_format_price():
    assert format_price(1234) == "$12.34"
    assert format_price(5) == "$0.05"


def test_sales_report_total():
    orders = [Order("o1", [OrderLine("PEN", 2)]), Order("o2", [OrderLine("BAG", 1)])]
    report = sales_report(orders, CATALOG)
    assert report.splitlines()[-1].endswith("$48.00")


def test_receipt():
    text = render_receipt(Order("o1", [OrderLine("PEN", 2)]), CATALOG)
    assert "2 x Pen: $3.00" in text
    assert text.endswith("Total (incl. tax): $3.24")
