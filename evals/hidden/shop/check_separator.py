"""Exit 1 unless both separator lines of the sales report are 30 '=' characters."""

import sys

from shop import Order, OrderLine, Product
from shop.report import sales_report

lines = sales_report([Order("o1", [OrderLine("P", 1)])], {"P": Product("P", "P", 100)}).splitlines()
if lines[1] != "=" * 30 or lines[3] != "=" * 30:
    print("unexpected report:", *lines, sep="\n  ")
    sys.exit(1)
print("separators ok")
