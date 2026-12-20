"""Session locks and rate limiters: one contract, run against the in-process and Redis versions."""

from __future__ import annotations

import asyncio

import fakeredis
import pytest

from tracecode.adapters.coordination import (
    LocalRateLimiter,
    LocalSessionLock,
    RedisRateLimiter,
    RedisSessionLock,
)
from tracecode.adapters.llm.fake_llm import ManualClock


async def _yield_sleep(_seconds: float) -> None:
    await asyncio.sleep(0)


@pytest.fixture(params=["local", "redis"])
def lock(request):
    if request.param == "local":
        return LocalSessionLock()
    return RedisSessionLock(fakeredis.FakeAsyncRedis(), ttl_ms=10_000)


async def test_lock_is_exclusive_until_released(lock):
    first = await lock.acquire("session:t:u:s1")
    assert first is not None
    assert await lock.acquire("session:t:u:s1") is None
    assert await lock.acquire("session:t:u:s2") is not None  # other keys are independent
    await first.release()
    again = await lock.acquire("session:t:u:s1")
    assert again is not None
    await again.release()


async def test_release_is_idempotent_and_never_frees_a_newer_holder(lock):
    first = await lock.acquire("k")
    await first.release()
    second = await lock.acquire("k")
    await first.release()  # stale holder releasing again
    assert await lock.acquire("k") is None  # the second holder still has it
    await second.release()


async def test_concurrent_acquire_has_one_winner(lock):
    leases = await asyncio.gather(*(lock.acquire("hot") for _ in range(20)))
    winners = [lease for lease in leases if lease is not None]
    assert len(winners) == 1
    await winners[0].release()


# ------------------------------------------------------------- redis specifics


async def test_redis_lock_sets_a_ttl_and_renews_it():
    r = fakeredis.FakeAsyncRedis()
    renewals = 0

    async def sleep(_s):
        nonlocal renewals
        renewals += 1
        await asyncio.sleep(0)

    lock = RedisSessionLock(r, ttl_ms=5_000, sleep=sleep)
    lease = await lock.acquire("k")
    assert 0 < await r.pttl("tracecode:lock:k") <= 5_000
    for _ in range(5):
        await asyncio.sleep(0)
    assert renewals >= 2 and not lease.lost.is_set()
    await lease.release()
    assert await r.exists("tracecode:lock:k") == 0


async def test_redis_lease_reports_lost_when_another_token_holds_the_key():
    r = fakeredis.FakeAsyncRedis()
    lock = RedisSessionLock(r, ttl_ms=5_000, sleep=_yield_sleep)
    lease = await lock.acquire("k")
    await r.set("tracecode:lock:k", "someone-else")  # our lock expired and was taken over
    await asyncio.wait_for(lease.lost.wait(), 1)
    await lease.release()
    assert await r.get("tracecode:lock:k") == b"someone-else"  # release never deletes another holder's lock


async def test_redis_lease_reports_lost_after_a_ttl_without_successful_renewal():
    r = fakeredis.FakeAsyncRedis()
    clock = ManualClock()

    async def sleep(s):
        clock.advance(s)
        await asyncio.sleep(0)

    lock = RedisSessionLock(r, ttl_ms=3_000, sleep=sleep, clock=clock)
    lease = await lock.acquire("k")

    async def unreachable(*_a, **_k):
        raise ConnectionError("redis down")

    lock.renew = unreachable  # type: ignore[method-assign]
    await asyncio.wait_for(lease.lost.wait(), 1)
    assert clock.monotonic() - 1000.0 >= 3.0  # gave up only after a whole ttl
    await lease.release()


# ---------------------------------------------------------------- rate limits


@pytest.fixture(params=["local", "redis"])
def limiter_and_clock(request):
    clock = ManualClock()
    if request.param == "local":
        return LocalRateLimiter(capacity=3, rate=1.0, clock=clock), clock
    return RedisRateLimiter(fakeredis.FakeAsyncRedis(), capacity=3, rate=1.0, clock=clock), clock


async def test_token_bucket_allows_a_burst_then_refills(limiter_and_clock):
    limiter, clock = limiter_and_clock
    assert [(await limiter.take("u")).allowed for _ in range(4)] == [True, True, True, False]
    denied = await limiter.take("u")
    assert not denied.allowed and denied.retry_after_s == pytest.approx(1.0)
    assert (await limiter.take("other")).allowed  # buckets are per key
    clock.advance(1.0)
    assert (await limiter.take("u")).allowed
    assert not (await limiter.take("u")).allowed
    clock.advance(100)
    assert [(await limiter.take("u")).allowed for _ in range(4)] == [True, True, True, False]  # capped


async def test_redis_rate_limiter_uses_the_redis_clock_by_default():
    limiter = RedisRateLimiter(fakeredis.FakeAsyncRedis(), capacity=1, rate=0.001)
    assert (await limiter.take("u")).allowed
    decision = await limiter.take("u")
    assert not decision.allowed and decision.retry_after_s > 100
