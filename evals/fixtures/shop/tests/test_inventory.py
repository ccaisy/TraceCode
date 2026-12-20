import pytest

from shop import Order, OrderLine, OutOfStock, checkout


def test_reserve_takes_stock(inventory):
    inventory.reserve(Order("o1", [OrderLine("PEN", 2)]))
    assert inventory.get("PEN").stock == 1


def test_reserve_out_of_stock(inventory):
    with pytest.raises(OutOfStock):
        inventory.reserve(Order("o1", [OrderLine("PEN", 5)]))


def test_restock(inventory):
    inventory.restock("PEN", 7)
    assert inventory.get("PEN").stock == 10


def test_low_stock(inventory):
    assert {p.sku for p in inventory.low_stock()} == {"PEN", "BOOK"}


def test_checkout_charges_total(inventory):
    assert checkout(Order("o1", [OrderLine("BOOK", 1)]), inventory) == 1296
    assert inventory.get("BOOK").stock == 3
