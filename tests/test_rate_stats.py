import math

import pytest

from crawler.rate_stats import RateStats


def record(stats: RateStats, *times: float) -> RateStats:
    for t in times:
        stats.record_request(t)
    return stats


def test_empty_stats() -> None:
    stats = RateStats()

    assert stats.total_requests == 0
    assert stats.avg_interval == 0.0
    assert stats.requests_per_sec == 0.0
    assert stats.current_requests_per_sec == 0.0
    assert stats.blocked_count == 0


def test_single_request_has_no_rate() -> None:
    stats = record(RateStats(), 5.0)

    assert stats.total_requests == 1
    assert stats.avg_interval == 0.0
    assert stats.requests_per_sec == 0.0


def test_avg_interval_and_rate() -> None:
    stats = record(RateStats(), 0.0, 0.5, 1.0)

    assert stats.avg_interval == 0.5
    assert stats.requests_per_sec == 2.0  # 3 запроса — 2 промежутка, а не 3


def test_rate_is_inverse_of_interval() -> None:
    stats = record(RateStats(), 0.0, 0.2, 0.3, 0.9)

    assert stats.requests_per_sec == pytest.approx(1 / stats.avg_interval)


def test_current_rate_uses_only_recent_window() -> None:
    stats = record(RateStats(window=1.0), 0.0, 1.0, 2.0, 10.0, 10.1, 10.2)

    # среднее за весь обход учитывает медленное начало…
    assert stats.avg_interval == pytest.approx(10.2 / 5)
    # …а текущая скорость — только последнюю секунду
    assert stats.current_requests_per_sec == pytest.approx(10.0)
    assert stats.total_requests == 6


def test_simultaneous_requests_do_not_divide_by_zero() -> None:
    stats = record(RateStats(), 1.0, 1.0, 1.0)

    assert stats.avg_interval == 0.0
    assert stats.requests_per_sec == 0.0


def test_blocked_urls_are_recorded() -> None:
    stats = RateStats()
    stats.record_blocked("https://a.com/private")
    stats.record_blocked("https://a.com/admin")

    assert stats.blocked_count == 2
    assert stats.blocked_urls == ("https://a.com/private", "https://a.com/admin")


def test_timestamps_must_not_go_back() -> None:
    stats = record(RateStats(), 1.0)

    with pytest.raises(ValueError, match="non-decreasing"):
        stats.record_request(0.5)


@pytest.mark.parametrize("at", [math.nan, math.inf])
def test_timestamp_must_be_finite(at: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        RateStats().record_request(at)


@pytest.mark.parametrize("window", [0.0, -1.0, math.nan, math.inf])
def test_invalid_window(window: float) -> None:
    with pytest.raises(ValueError, match="window"):
        RateStats(window=window)
