import pytest

from shop import Inventory, Order, OrderLine, OutOfStock, Product


def make():
    inv = Inventory()
    inv.add(Product("A", "A", 100, stock=5))
    inv.add(Product("B", "B", 100, stock=1))
    return inv


def test_failed_reservation_changes_nothing():
    inv = make()
    with pytest.raises(OutOfStock):
        inv.reserve(Order("o", [OrderLine("A", 2), OrderLine("B", 3)]))
    assert inv.get("A").stock == 5
    assert inv.get("B").stock == 1


def test_successful_reservation():
    inv = make()
    inv.reserve(Order("o", [OrderLine("A", 2), OrderLine("A", 1), OrderLine("B", 1)]))
    assert inv.get("A").stock == 2
    assert inv.get("B").stock == 0
