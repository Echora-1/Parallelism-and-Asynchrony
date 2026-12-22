import dataclasses
import math
import random
from typing import Any

import pytest

from crawler.retry import RetryPolicy


def test_defaults() -> None:
    policy = RetryPolicy()

    assert policy.max_retries == 3
    assert policy.backoff_factor == 2.0


def test_delay_grows_exponentially() -> None:
    policy = RetryPolicy(base_delay=0.5, backoff_factor=2.0, max_delay=100)

    assert [policy.delay(i) for i in range(4)] == [0.5, 1.0, 2.0, 4.0]


def test_custom_backoff_factor() -> None:
    policy = RetryPolicy(base_delay=1.0, backoff_factor=3.0, max_delay=100)

    assert [policy.delay(i) for i in range(4)] == [1.0, 3.0, 9.0, 27.0]


def test_factor_one_gives_constant_delay() -> None:
    policy = RetryPolicy(base_delay=2.0, backoff_factor=1.0)

    assert [policy.delay(i) for i in range(3)] == [2.0, 2.0, 2.0]


def test_delay_is_capped_by_max_delay() -> None:
    policy = RetryPolicy(base_delay=1.0, max_delay=5.0)

    assert policy.delay(10) == 5.0
    assert policy.delay(10_000) == 5.0


def test_retry_after_raises_the_delay() -> None:
    policy = RetryPolicy(base_delay=0.5, max_delay=30.0)

    assert policy.delay(0, retry_after=7.0) == 7.0


def test_retry_after_never_lowers_the_backoff() -> None:
    policy = RetryPolicy(base_delay=4.0, max_delay=30.0)

    assert policy.delay(0, retry_after=1.0) == 4.0


def test_retry_after_is_capped_by_max_delay() -> None:
    policy = RetryPolicy(max_delay=10.0)

    assert policy.delay(0, retry_after=3600.0) == 10.0


def test_jitter_stays_in_range_and_under_cap() -> None:
    policy = RetryPolicy(base_delay=1.0, jitter=0.5, max_delay=1.2)
    rng = random.Random(42)

    delays = [policy.delay(0, rng=rng) for _ in range(200)]

    assert all(1.0 <= d <= 1.2 for d in delays)
    assert len(set(delays)) > 1


def test_jitter_is_reproducible_with_seed() -> None:
    policy = RetryPolicy(jitter=1.0)

    first = [policy.delay(i, rng=random.Random(7)) for i in range(3)]
    second = [policy.delay(i, rng=random.Random(7)) for i in range(3)]

    assert first == second


@pytest.mark.parametrize(
    ("max_retries", "attempt", "expected"),
    [(3, 0, True), (3, 2, True), (3, 3, False), (3, 4, False), (0, 0, False)],
)
def test_should_retry(max_retries: int, attempt: int, expected: bool) -> None:
    assert RetryPolicy(max_retries=max_retries).should_retry(attempt) is expected


def test_timeout_scale() -> None:
    policy = RetryPolicy(timeout_factor=1.5)

    assert [policy.timeout_scale(i) for i in range(3)] == [1.0, 1.5, 2.25]


def test_timeout_scale_default_keeps_timeout() -> None:
    assert RetryPolicy().timeout_scale(5) == 1.0


def test_policy_is_frozen() -> None:
    policy = RetryPolicy()

    with pytest.raises(dataclasses.FrozenInstanceError):
        policy.max_retries = 10  # type: ignore[misc]


def test_policies_compare_and_hash_by_value() -> None:
    assert RetryPolicy(max_retries=2) == RetryPolicy(max_retries=2)
    assert len({RetryPolicy(), RetryPolicy()}) == 1


def test_replace_creates_a_variant() -> None:
    base = RetryPolicy(max_retries=3, base_delay=1.0)

    server_errors = dataclasses.replace(base, max_retries=1)

    assert server_errors.max_retries == 1
    assert server_errors.base_delay == 1.0
    assert base.max_retries == 3


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"max_retries": -1}, "max_retries"),
        ({"base_delay": -0.1}, "base_delay"),
        ({"base_delay": math.nan}, "base_delay"),
        ({"max_delay": math.inf}, "max_delay"),
        ({"jitter": -1.0}, "jitter"),
        ({"backoff_factor": 0.5}, "backoff_factor"),
        ({"backoff_factor": math.inf}, "backoff_factor"),
        ({"timeout_factor": 0.9}, "timeout_factor"),
    ],
)
def test_rejects_bad_values(kwargs: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        RetryPolicy(**kwargs)


@pytest.mark.parametrize("value", [2.5, True, "3"])
def test_rejects_non_int_max_retries(value: Any) -> None:
    with pytest.raises(TypeError, match="max_retries"):
        RetryPolicy(max_retries=value)


@pytest.mark.parametrize("method", ["should_retry", "delay", "timeout_scale"])
def test_rejects_negative_attempt(method: str) -> None:
    with pytest.raises(ValueError, match="attempt"):
        getattr(RetryPolicy(), method)(-1)
