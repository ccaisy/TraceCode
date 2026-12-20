from shop import apply_coupon


def test_welcome5():
    assert apply_coupon(2000, "WELCOME5") == 1500
    assert apply_coupon(10000, "WELCOME5") == 9500
    assert apply_coupon(1999, "WELCOME5") == 1999


def test_existing_coupons_unchanged():
    assert apply_coupon(6000, "SAVE10") == 5400
    assert apply_coupon(3000, "FLAT500") == 2500
