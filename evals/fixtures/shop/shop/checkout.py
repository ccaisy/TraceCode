"""Checkout: reserve stock, then compute what the customer pays."""

from .inventory import Inventory
from .models import Order
from .pricing import order_total


def checkout(order: Order, inventory: Inventory) -> int:
    """Reserve stock for `order` and return the amount to charge, in cents."""
    inventory.reserve(order)
    return order_total(order, inventory.catalog)
