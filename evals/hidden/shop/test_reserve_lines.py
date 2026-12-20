import pytest

from shop import Inventory, Order, OrderLine, OutOfStock, Product, checkout


def make():
    inv = Inventory()
    inv.add(Product("A", "A", 1000, stock=5))
    return inv


def test_reserve_takes_lines():
    inv = make()
    inv.reserve([OrderLine("A", 2), OrderLine("A", 1)])
    assert inv.get("A").stock == 2


def test_reserve_lines_out_of_stock():
    inv = make()
    with pytest.raises(OutOfStock):
        inv.reserve([OrderLine("A", 6)])
    assert inv.get("A").stock == 5


def test_checkout_still_works():
    inv = make()
    assert checkout(Order("o1", [OrderLine("A", 1)]), inv) == 1080
    assert inv.get("A").stock == 4
