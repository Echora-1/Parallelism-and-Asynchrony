import math
import random

import pytest

from crawler.delays import backoff, jittered


def test_backoff_doubles_each_attempt() -> None:
    assert [backoff(i) for i in range(5)] == [1.0, 2.0, 4.0, 8.0, 16.0]


def test_backoff_is_capped() -> None:
    assert backoff(10, base=1.0, cap=30.0) == 30.0


def test_backoff_huge_attempt_does_not_overflow() -> None:
    assert backoff(10_000) == 30.0


def test_backoff_custom_base() -> None:
    assert backoff(3, base=0.5, cap=100) == 4.0


def test_jittered_stays_in_range() -> None:
    rng = random.Random(42)
    values = [jittered(1.0, 0.5, rng) for _ in range(1000)]

    assert all(1.0 <= v <= 1.5 for v in values)
    assert len(set(values)) > 1  # действительно случайно, а не константа


def test_jittered_is_reproducible_with_seed() -> None:
    first = [jittered(1.0, 1.0, random.Random(7)) for _ in range(3)]
    second = [jittered(1.0, 1.0, random.Random(7)) for _ in range(3)]
    assert first == second


def test_zero_jitter_returns_base() -> None:
    assert jittered(2.0, 0.0) == 2.0


@pytest.mark.parametrize("value", [-1.0, math.nan, math.inf])
def test_jittered_rejects_bad_numbers(value: float) -> None:
    with pytest.raises(ValueError, match="base"):
        jittered(value, 1.0)
    with pytest.raises(ValueError, match="jitter"):
        jittered(1.0, value)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"attempt": -1}, "attempt"),
        ({"attempt": 0, "base": -1.0}, "base"),
        ({"attempt": 0, "base": math.nan}, "base"),
        ({"attempt": 0, "cap": math.inf}, "cap"),
    ],
)
def test_backoff_rejects_bad_arguments(kwargs: dict[str, float], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        backoff(**kwargs)  # type: ignore[arg-type]
