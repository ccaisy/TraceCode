from decimal import Decimal

from shop import apply_coupon, pricing, tax
from shop.config import COUPONS, TAX_RATE


def test_constants_live_in_config():
    assert TAX_RATE == Decimal("0.08")
    assert COUPONS["SAVE10"] == ("percent", 10, 5000)
    assert set(COUPONS) == {"SAVE10", "FLAT500", "BIGSPENDER"}
    assert getattr(pricing, "COUPONS", COUPONS) is COUPONS  # imported, not copied


def test_behaviour_unchanged():
    assert apply_coupon(6000, "SAVE10") == 5400
    assert tax(1257) == 101
