from shop import tax


def test_tax_rounds_half_up_to_cents():
    assert tax(1257) == 101
    assert tax(1256) == 100
    assert tax(6) == 0
    assert tax(7) == 1
