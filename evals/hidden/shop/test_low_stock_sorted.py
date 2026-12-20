from shop import Inventory, Product


def test_low_stock_sorted_by_stock_then_sku():
    inv = Inventory()
    for sku, stock in [("D", 4), ("C", 1), ("A", 9), ("B", 4), ("E", 0)]:
        inv.add(Product(sku, sku, 100, stock=stock))
    assert [p.sku for p in inv.low_stock()] == ["E", "C", "B", "D"]
    assert [p.sku for p in inv.low_stock(threshold=2)] == ["E", "C"]
