import pytest

from shop import Inventory, Product


@pytest.fixture
def inventory():
    inv = Inventory()
    inv.add(Product("PEN", "Pen", 150, stock=3))
    inv.add(Product("BOOK", "Notebook", 1200, stock=4))
    inv.add(Product("BAG", "Bag", 4500, stock=10))
    return inv
