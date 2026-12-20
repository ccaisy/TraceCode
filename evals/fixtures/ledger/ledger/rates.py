"""Currency conversion. All rates are quoted against USD as the pivot currency."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from .errors import RateError
from .money import SYMBOLS, fmt_money


class RateTable:
    """`set_rate("EUR", "1.10")` means 1 EUR = 1.10 USD."""

    def __init__(self) -> None:
        self._usd_per_unit: dict[str, Decimal] = {"USD": Decimal(1)}

    def set_rate(self, currency: str, usd_per_unit: str | Decimal) -> None:
        code = currency.upper()
        rate = Decimal(str(usd_per_unit))
        if rate <= 0:
            raise RateError(f"rate for {code} must be positive")
        if code == "USD":
            raise RateError("USD is the pivot currency and cannot be changed")
        self._usd_per_unit[code] = rate

    def rate(self, currency: str) -> Decimal:
        try:
            return self._usd_per_unit[currency.upper()]
        except KeyError:
            raise RateError(f"no rate for {currency.upper()}") from None

    def currencies(self) -> list[str]:
        return sorted(self._usd_per_unit)

    def cross_rate(self, src: str, dst: str) -> Decimal:
        """How many `dst` units one `src` unit buys."""
        return self.rate(src) / self.rate(dst)

    def convert(self, cents: int, src: str, dst: str) -> int:
        """Convert an amount in cents; the result is rounded half away from zero to whole cents."""
        value = Decimal(cents) * self.cross_rate(src, dst)
        return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))

    def convert_all(self, amounts: dict[str, int], dst: str) -> int:
        """Sum amounts given per currency, converted into `dst`."""
        return sum(self.convert(c, cur, dst) for cur, c in sorted(amounts.items()))

    def quote(self, cents: int, src: str, dst: str) -> str:
        """'EUR 10.00 = USD 11.00' style text; symbols are used for currencies that have one."""
        symbols = {code: sym for sym, code in SYMBOLS.items()}
        a = fmt_money(cents, symbols.get(src.upper(), src.upper() + " "))
        b = fmt_money(self.convert(cents, src, dst), symbols.get(dst.upper(), dst.upper() + " "))
        return f"{a} = {b}"
