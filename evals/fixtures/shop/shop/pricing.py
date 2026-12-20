"""Order pricing: subtotals, coupons and tax. All amounts are integer cents."""

from decimal import ROUND_HALF_UP, Decimal

from .models import Order, Product

TAX_RATE = Decimal("0.08")

# code -> (kind, value, minimum subtotal in cents)
#   percent: `value` percent off; fixed: `value` cents off
COUPONS = {
    "SAVE10": ("percent", 10, 5000),
    "FLAT500": ("fixed", 500, 2500),
    "BIGSPENDER": ("percent", 20, 20000),
}


def line_total(product: Product, qty: int) -> int:
    return product.price_cents * qty


def order_subtotal(order: Order, catalog: dict[str, Product]) -> int:
    return sum(line_total(catalog[line.sku], line.qty) for line in order.lines)


def apply_coupon(subtotal: int, code: str | None) -> int:
    """Subtotal after the coupon's discount. Unknown codes and unmet minimums change nothing."""
    if code is None or code not in COUPONS:
        return subtotal
    kind, value, minimum = COUPONS[code]
    if subtotal < minimum:
        return subtotal
    if kind == "percent":
        discount = subtotal * value // 100
    else:
        discount = value
    return max(0, subtotal - discount)


def tax(amount: int, rate: Decimal = TAX_RATE) -> int:
    """Tax on `amount` cents, rounded to the nearest cent (halves round up)."""
    return int((Decimal(amount) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def order_total(order: Order, catalog: dict[str, Product]) -> int:
    """What the customer pays: subtotal, minus the coupon, plus tax."""
    discounted = apply_coupon(order_subtotal(order, catalog), order.coupon)
    return discounted + tax(discounted)
