"""Plain data types. Prices are integer cents."""

from dataclasses import dataclass, field


@dataclass
class Product:
    sku: str
    name: str
    price_cents: int
    stock: int = 0


@dataclass(frozen=True)
class OrderLine:
    sku: str
    qty: int


@dataclass
class Order:
    id: str
    lines: list[OrderLine] = field(default_factory=list)
    coupon: str | None = None
