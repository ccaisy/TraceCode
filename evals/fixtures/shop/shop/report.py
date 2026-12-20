"""Plain-text sales report."""

from .models import Order, Product
from .pricing import order_subtotal


def format_price(cents: int) -> str:
    """1234 -> '$12.34'."""
    return f"${cents // 100}.{cents % 100:02d}"


def sales_report(orders: list[Order], catalog: dict[str, Product]) -> str:
    lines = ["Sales report", "------------------------------"]
    revenue = 0
    for order in orders:
        subtotal = order_subtotal(order, catalog)
        revenue += subtotal
        lines.append(f"{order.id:<12}{format_price(subtotal):>18}")
    lines.append("------------------------------")
    lines.append(f"{'Total':<12}{format_price(revenue):>18}")
    return "\n".join(lines)
