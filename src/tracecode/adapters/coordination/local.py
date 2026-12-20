"""In-process session lock and rate limiter: one API process, no Redis.

Same semantics as the Redis versions (and the same contract tests), so a
single-process deployment and the tests need no server. They coordinate only
the coroutines of this process: with several API replicas use Redis.
"""

from __future__ import annotations

import asyncio
import uuid

from ...application.ports import ClockPort, RateDecision, SystemClock


class LocalLease:
    def __init__(self, owner: LocalSessionLock, key: str, token: str) -> None:
        self._owner = owner
        self.key = key
        self.token = token
        self._lost = asyncio.Event()

    @property
    def lost(self) -> asyncio.Event:
        return self._lost

    async def release(self) -> None:
        if self._owner._held.get(self.key) is self:
            del self._owner._held[self.key]


class LocalSessionLock:
    def __init__(self) -> None:
        self._held: dict[str, LocalLease] = {}

    async def acquire(self, key: str) -> LocalLease | None:
        # No await between the check and the insert: atomic on one event loop.
        if key in self._held:
            return None
        lease = LocalLease(self, key, uuid.uuid4().hex)
        self._held[key] = lease
        return lease

    def held(self, key: str) -> bool:
        return key in self._held


class LocalRateLimiter:
    """Token bucket per key: `capacity` tokens, refilled at `rate` tokens per second."""

    def __init__(self, capacity: float, rate: float, clock: ClockPort | None = None) -> None:
        if capacity <= 0 or rate <= 0:
            raise ValueError("capacity and rate must be positive")
        self.capacity = capacity
        self.rate = rate
        self.clock = clock or SystemClock()
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, at)

    async def take(self, key: str, cost: float = 1.0) -> RateDecision:
        now = self.clock.monotonic()
        tokens, at = self._buckets.get(key, (self.capacity, now))
        tokens = min(self.capacity, tokens + max(0.0, now - at) * self.rate)
        if tokens >= cost:
            self._buckets[key] = (tokens - cost, now)
            return RateDecision(True)
        self._buckets[key] = (tokens, now)
        return RateDecision(False, (cost - tokens) / self.rate)
