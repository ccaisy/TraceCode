from shop import apply_coupon


def test_minimum_is_inclusive():
    assert apply_coupon(5000, "SAVE10") == 4500
    assert apply_coupon(2500, "FLAT500") == 2000
    assert apply_coupon(20000, "BIGSPENDER") == 16000


def test_below_minimum_unchanged():
    assert apply_coupon(4999, "SAVE10") == 4999
    assert apply_coupon(2499, "FLAT500") == 2499
