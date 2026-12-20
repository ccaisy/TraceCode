"""Redis session lock and rate limiter (phase 5b.3), shared by every API replica.

Lock: `SET key token NX PX ttl`. The token is random per acquisition; renewal
and release are Lua scripts that act only if the key still holds *our* token
("check then act" in one atomic step), so a holder whose lock already expired
can never extend or delete the next holder's lock. A background task renews at
ttl/3; when a renewal finds another token, or no renewal has succeeded for a
whole ttl (Redis unreachable), the lease reports `lost` and the service cancels
the turn.

Known limit: a holder that is paused (GC, overloaded host) past the ttl cannot
notice in time; a fencing token checked by the session store would close that
gap (the JSONL store cannot check one; a database store with a version column can).

Rate limit: token bucket in one Lua script (read, refill, take, write), with
Redis' own clock (`TIME`) so replicas with skewed clocks agree.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any

from ...application.ports import ClockPort, RateDecision, SystemClock

_RENEW = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

# KEYS[1] bucket; ARGV: capacity, rate (tokens/s), cost, now (seconds; "" = Redis TIME)
_TAKE = """
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local now = tonumber(ARGV[4])
if now == nil then
  local t = redis.call('TIME')
  now = tonumber(t[1]) + tonumber(t[2]) / 1000000
end
local state = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = tonumber(state[1]) or capacity
local at = tonumber(state[2]) or now
tokens = math.min(capacity, tokens + math.max(0, now - at) * rate)
local allowed = 0
local retry = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry = (cost - tokens) / rate
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'at', tostring(now))
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity / rate * 1000) + 1000)
return {allowed, tostring(retry)}
"""


class RedisLease:
    def __init__(self, lock: RedisSessionLock, key: str, token: str) -> None:
        self._lock = lock
        self.key = key
        self.token = token
        self._lost = asyncio.Event()
        self._released = False
        self._renewer: asyncio.Task[None] | None = None

    @property
    def lost(self) -> asyncio.Event:
        return self._lost

    def _start(self) -> None:
        self._renewer = asyncio.get_running_loop().create_task(self._renew_forever())

    async def _renew_forever(self) -> None:
        lock = self._lock
        last_ok = lock.clock.monotonic()
        while not self._released:
            await lock.sleep(lock.ttl_ms / 3000)
            if self._released:
                return
            try:
                renewed = await lock.renew(self.key, self.token)
            except Exception:  # Redis unreachable: keep trying while the lock may still be ours
                renewed = None
            now = lock.clock.monotonic()
            if renewed:
                last_ok = now
            elif renewed is not None or (now - last_ok) * 1000 >= lock.ttl_ms:
                # 0 = the key holds another token (or expired); or no renewal for a whole ttl
                self._lost.set()
                return

    async def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._renewer is not None:
            self._renewer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._renewer
        with contextlib.suppress(Exception):  # an unreachable Redis lets the key expire on its own
            await self._lock.release_token(self.key, self.token)


class RedisSessionLock:
    def __init__(
        self, redis: Any, *, ttl_ms: int = 30_000, prefix: str = "tracecode:lock:",
        clock: ClockPort | None = None, sleep: Any = asyncio.sleep,
    ) -> None:
        """`redis` is a `redis.asyncio.Redis` (or a compatible fake)."""
        self.redis = redis
        self.ttl_ms = ttl_ms
        self.prefix = prefix
        self.clock = clock or SystemClock()
        self.sleep = sleep
        self._renew = redis.register_script(_RENEW)
        self._release = redis.register_script(_RELEASE)

    async def acquire(self, key: str) -> RedisLease | None:
        full = self.prefix + key
        token = uuid.uuid4().hex
        if not await self.redis.set(full, token, nx=True, px=self.ttl_ms):
            return None
        lease = RedisLease(self, full, token)
        lease._start()
        return lease

    async def renew(self, full_key: str, token: str) -> int:
        return int(await self._renew(keys=[full_key], args=[token, self.ttl_ms]))

    async def release_token(self, full_key: str, token: str) -> int:
        return int(await self._release(keys=[full_key], args=[token]))


class RedisRateLimiter:
    def __init__(
        self, redis: Any, capacity: float, rate: float, *, prefix: str = "tracecode:rate:",
        clock: ClockPort | None = None,
    ) -> None:
        """`clock` = None uses Redis' clock (production); tests pass a manual one."""
        if capacity <= 0 or rate <= 0:
            raise ValueError("capacity and rate must be positive")
        self.redis = redis
        self.capacity = capacity
        self.rate = rate
        self.prefix = prefix
        self.clock = clock
        self._take = redis.register_script(_TAKE)

    async def take(self, key: str, cost: float = 1.0) -> RateDecision:
        now = "" if self.clock is None else repr(self.clock.monotonic())
        allowed, retry = await self._take(keys=[self.prefix + key], args=[self.capacity, self.rate, cost, now])
        return RateDecision(bool(int(allowed)), float(retry))
