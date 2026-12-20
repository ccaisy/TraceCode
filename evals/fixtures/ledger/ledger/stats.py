"""Descriptive statistics on lists of numbers."""

from __future__ import annotations

import math
from collections.abc import Sequence

from .errors import LedgerError


def _need(values: Sequence[float]) -> None:
    if not values:
        raise LedgerError("no values")


def mean(values: Sequence[float]) -> float:
    _need(values)
    return sum(values) / len(values)


def median(values: Sequence[float]) -> float:
    _need(values)
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def percentile(values: Sequence[float], p: float) -> float:
    """Percentile with linear interpolation between closest ranks (p in 0..100)."""
    _need(values)
    if not 0 <= p <= 100:
        raise LedgerError("p must be between 0 and 100")
    ordered = sorted(values)
    rank = p / 100 * (len(ordered) - 1)
    low = math.floor(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    low = min(low, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * frac


def stdev(values: Sequence[float]) -> float:
    """Population standard deviation."""
    _need(values)
    m = mean(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / len(values))


def moving_average(values: Sequence[float], window: int) -> list[float]:
    """Trailing averages; the first window-1 positions use the values available so far."""
    if window <= 0:
        raise LedgerError("window must be positive")
    out = []
    for i in range(len(values)):
        chunk = values[max(0, i - window + 1) : i + 1]
        out.append(sum(chunk) / len(chunk))
    return out


def histogram(values: Sequence[float], bins: int, lo: float, hi: float) -> list[int]:
    """Counts per equal-width bin over [lo, hi); values outside the range are ignored."""
    if bins <= 0 or hi <= lo:
        raise LedgerError("invalid histogram range")
    width = (hi - lo) / bins
    counts = [0] * bins
    for v in values:
        if lo <= v < hi:
            counts[int((v - lo) / width)] += 1
    return counts
