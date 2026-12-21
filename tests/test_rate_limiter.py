import asyncio
import math
import random
import time
from collections.abc import Iterable

import pytest

from crawler.rate_limiter import RateLimiter

# asyncio.sleep может проснуться на доли миллисекунды раньше — небольшой допуск.
TOLERANCE = 0.01


async def start_times(limiter: RateLimiter, domains: Iterable[str | None]) -> list[float]:
    """Запускает acquire одновременно и возвращает моменты, когда каждый был пропущен."""

    async def one(domain: str | None) -> float:
        await limiter.acquire(domain)
        return time.monotonic()

    return sorted(await asyncio.gather(*(one(d) for d in domains)))


def gaps(times: list[float]) -> list[float]:
    return [b - a for a, b in zip(times, times[1:], strict=False)]


def spread(times: list[float]) -> float:
    return times[-1] - times[0]


# --- один домен / разные домены / глобальный лимит ---


async def test_one_domain_is_limited() -> None:
    times = await start_times(RateLimiter(10), ["a.com"] * 5)

    assert all(g >= 0.1 - TOLERANCE for g in gaps(times)), gaps(times)
    assert spread(times) < 0.6


async def test_first_request_is_not_delayed() -> None:
    limiter = RateLimiter(1)
    start = time.monotonic()
    await limiter.acquire("a.com")

    assert time.monotonic() - start < 0.05


async def test_different_domains_run_in_parallel() -> None:
    times = await start_times(RateLimiter(10), ["a.com", "b.com", "c.com", "d.com", "e.com"])

    assert spread(times) < 0.05


async def test_each_domain_has_its_own_limit() -> None:
    limiter = RateLimiter(10)
    a_times, b_times = await asyncio.gather(
        start_times(limiter, ["a.com"] * 3), start_times(limiter, ["b.com"] * 3)
    )

    assert all(g >= 0.1 - TOLERANCE for g in gaps(a_times) + gaps(b_times))
    assert abs(a_times[0] - b_times[0]) < 0.05  # b.com не ждал a.com


async def test_global_limit_covers_all_domains() -> None:
    limiter = RateLimiter(10, per_domain=False)
    times = await start_times(limiter, ["a.com", "b.com", "c.com", "d.com", "e.com"])

    assert all(g >= 0.1 - TOLERANCE for g in gaps(times)), gaps(times)


async def test_global_limit_without_domain() -> None:
    times = await start_times(RateLimiter(10, per_domain=False), [None] * 3)

    assert all(g >= 0.1 - TOLERANCE for g in gaps(times))


async def test_domain_is_required_in_per_domain_mode() -> None:
    with pytest.raises(ValueError, match="domain is required"):
        await RateLimiter(10).acquire()


async def test_domain_is_case_insensitive() -> None:
    times = await start_times(RateLimiter(10), ["A.com", "a.com", "a.COM"])

    assert all(g >= 0.1 - TOLERANCE for g in gaps(times))


async def test_no_rate_means_no_waiting() -> None:
    times = await start_times(RateLimiter(None), ["a.com"] * 5)

    assert spread(times) < 0.05


# --- минимальные интервалы (min_delay и Crawl-delay) ---


async def test_min_interval_applies_to_every_domain() -> None:
    times = await start_times(RateLimiter(None, min_interval=0.1), ["a.com"] * 3)

    assert all(g >= 0.1 - TOLERANCE for g in gaps(times))


async def test_set_min_interval_slows_down_one_domain() -> None:
    limiter = RateLimiter(100)
    limiter.set_min_interval("slow.com", 0.1)

    slow, fast = await asyncio.gather(
        start_times(limiter, ["slow.com"] * 3), start_times(limiter, ["fast.com"] * 3)
    )

    assert all(g >= 0.1 - TOLERANCE for g in gaps(slow))
    assert spread(fast) < 0.05


async def test_smaller_min_interval_does_not_speed_up() -> None:
    limiter = RateLimiter(10)
    limiter.set_min_interval("a.com", 0.01)

    times = await start_times(limiter, ["a.com"] * 3)

    assert all(g >= 0.1 - TOLERANCE for g in gaps(times))


async def test_crawl_delay_in_global_mode_affects_only_its_domain() -> None:
    limiter = RateLimiter(20, per_domain=False)
    limiter.set_min_interval("slow.com", 0.2)

    slow, fast = await asyncio.gather(
        start_times(limiter, ["slow.com"] * 3), start_times(limiter, ["fast.com"] * 3)
    )

    assert all(g >= 0.2 - TOLERANCE for g in gaps(slow))
    assert spread(fast) < 0.25  # 3 запроса по глобальному лимиту 20/с, без 0.2 с у slow.com


# --- jitter и отмена ---


async def test_jitter_adds_random_extra_delay() -> None:
    limiter = RateLimiter(20, jitter=0.05, rng=random.Random(1))
    times = await start_times(limiter, ["a.com"] * 6)

    assert all(0.05 - TOLERANCE <= g <= 0.1 + TOLERANCE for g in gaps(times)), gaps(times)
    assert max(gaps(times)) - min(gaps(times)) > 0.001


async def test_cancelled_waiter_does_not_consume_a_slot() -> None:
    limiter = RateLimiter(5)  # интервал 0.2 с
    await limiter.acquire("a.com")

    waiter = asyncio.create_task(limiter.acquire("a.com"))
    await asyncio.sleep(0.05)
    waiter.cancel()

    start = time.monotonic()
    await limiter.acquire("a.com")
    waited = time.monotonic() - start

    assert waited < 0.2  # ждали только остаток первого интервала, а не ещё один целиком


# --- валидация ---


@pytest.mark.parametrize("rps", [0.0, -1.0, math.nan, math.inf])
def test_invalid_requests_per_second(rps: float) -> None:
    with pytest.raises(ValueError, match="requests_per_second"):
        RateLimiter(rps)


@pytest.mark.parametrize("value", [-0.1, math.nan, math.inf])
def test_invalid_intervals(value: float) -> None:
    with pytest.raises(ValueError, match="min_interval"):
        RateLimiter(min_interval=value)
    with pytest.raises(ValueError, match="jitter"):
        RateLimiter(jitter=value)
    with pytest.raises(ValueError, match="seconds"):
        RateLimiter().set_min_interval("a.com", value)


def test_empty_domain_is_rejected() -> None:
    with pytest.raises(ValueError, match="domain"):
        RateLimiter().set_min_interval("", 1.0)
