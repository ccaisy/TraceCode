"""Receipt for a single order."""

from .models import Order, Product
from .pricing import line_total, order_total


def render_receipt(order: Order, catalog: dict[str, Product]) -> str:
    rows = [f"Receipt {order.id}"]
    for line in order.lines:
        product = catalog[line.sku]
        amount = line_total(product, line.qty)
        rows.append(f"{line.qty} x {product.name}: ${amount // 100}.{amount % 100:02d}")
    total = order_total(order, catalog)
    rows.append(f"Total (incl. tax): ${total // 100}.{total % 100:02d}")
    return "\n".join(rows)
