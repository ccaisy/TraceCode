from shop import Order, OrderLine, Product, apply_coupon, order_subtotal, order_total, tax

CATALOG = {
    "PEN": Product("PEN", "Pen", 150),
    "BAG": Product("BAG", "Bag", 4500),
}


def test_subtotal():
    order = Order("o1", [OrderLine("PEN", 2), OrderLine("BAG", 1)])
    assert order_subtotal(order, CATALOG) == 4800


def test_percent_coupon():
    assert apply_coupon(6000, "SAVE10") == 5400


def test_fixed_coupon():
    assert apply_coupon(3000, "FLAT500") == 2500


def test_coupon_below_minimum():
    assert apply_coupon(4000, "SAVE10") == 4000


def test_unknown_coupon():
    assert apply_coupon(6000, "NOPE") == 6000


def test_tax_rounds_to_nearest_cent():
    assert tax(1257) == 101
    assert tax(1256) == 100


def test_order_total():
    order = Order("o2", [OrderLine("BAG", 2)], coupon="SAVE10")
    assert order_total(order, CATALOG) == 8100 + 648
