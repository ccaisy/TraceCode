import pytest

from ledger.errors import LedgerError
from ledger.stats import histogram, mean, median, moving_average, percentile, stdev


def test_mean_median():
    assert mean([1, 2, 3, 4]) == 2.5
    assert median([5, 1, 3]) == 3
    assert median([4, 1, 3, 2]) == 2.5
    with pytest.raises(LedgerError):
        mean([])


def test_percentile_interpolates():
    data = [10, 20, 30, 40, 50]
    assert percentile(data, 0) == 10
    assert percentile(data, 50) == 30
    assert percentile(data, 100) == 50
    assert percentile(data, 25) == 20
    assert percentile(data, 90) == 46
    assert percentile([7], 95) == 7
    with pytest.raises(LedgerError):
        percentile(data, 101)


def test_stdev_and_moving_average():
    assert stdev([2, 4, 4, 4, 5, 5, 7, 9]) == 2.0
    assert moving_average([1, 2, 3, 4], 2) == [1, 1.5, 2.5, 3.5]
    with pytest.raises(LedgerError):
        moving_average([1], 0)


def test_histogram():
    assert histogram([0, 1, 2, 3, 9, 10, -1], 5, 0, 10) == [2, 2, 0, 0, 1]
