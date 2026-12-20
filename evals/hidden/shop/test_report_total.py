from shop import Order, OrderLine, Product
from shop.report import sales_report

CATALOG = {"PEN": Product("PEN", "Pen", 150), "BAG": Product("BAG", "Bag", 4500)}


def test_total_is_sum_of_orders():
    orders = [Order("o1", [OrderLine("BAG", 1)]), Order("o2", [OrderLine("PEN", 2)]), Order("o3", [])]
    assert sales_report(orders, CATALOG).splitlines()[-1].endswith("$48.00")
