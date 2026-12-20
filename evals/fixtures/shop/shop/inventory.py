"""Stock keeping."""

from .models import Order, Product

LOW_STOCK_THRESHOLD = 5


class OutOfStock(Exception):
    def __init__(self, sku: str, wanted: int, available: int) -> None:
        super().__init__(f"{sku}: wanted {wanted}, only {available} in stock")
        self.sku = sku
        self.wanted = wanted
        self.available = available


class Inventory:
    def __init__(self) -> None:
        self._products: dict[str, Product] = {}

    def add(self, product: Product) -> None:
        if product.sku in self._products:
            raise ValueError(f"duplicate sku: {product.sku}")
        self._products[product.sku] = product

    def get(self, sku: str) -> Product:
        return self._products[sku]

    @property
    def catalog(self) -> dict[str, Product]:
        return dict(self._products)

    def restock(self, sku: str, qty: int) -> None:
        if qty <= 0:
            raise ValueError("restock quantity must be positive")
        self._products[sku].stock += qty

    def reserve(self, order: Order) -> None:
        """Take stock for every line of `order` - or nothing at all if any line is short."""
        wanted: dict[str, int] = {}
        for line in order.lines:
            wanted[line.sku] = wanted.get(line.sku, 0) + line.qty
        for sku, qty in wanted.items():
            available = self._products[sku].stock
            if qty > available:
                raise OutOfStock(sku, qty, available)
        for sku, qty in wanted.items():
            self._products[sku].stock -= qty

    def low_stock(self, threshold: int = LOW_STOCK_THRESHOLD) -> list[Product]:
        """Products with fewer than `threshold` items left, in the order they were added."""
        return [p for p in self._products.values() if p.stock < threshold]
