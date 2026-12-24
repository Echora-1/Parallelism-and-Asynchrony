import json
from datetime import UTC, datetime, timedelta

import pytest

from crawler.client import PageEvent, PageOutcome
from crawler.stats import CrawlerStats

T0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def wall(self) -> datetime:
        return T0 + timedelta(seconds=self.now - 100.0)


def make_stats() -> tuple[CrawlerStats, FakeClock]:
    clock = FakeClock()
    return CrawlerStats(clock=clock, wall_clock=clock.wall), clock


def ok(url: str, status: int = 200, elapsed: float = 0.5) -> PageEvent:
    return PageEvent(url, PageOutcome.SUCCESS, status, elapsed, depth=0)


def fail(url: str, status: int | None, error_type: str, elapsed: float = 1.0) -> PageEvent:
    return PageEvent(url, PageOutcome.FAILED, status, elapsed, 0, error_type, "reason")


def blocked(url: str) -> PageEvent:
    return PageEvent(url, PageOutcome.BLOCKED, None, 0.01, depth=1)


def test_empty_stats() -> None:
    stats, _ = make_stats()

    assert stats.total_pages == 0
    assert stats.success_rate == 0.0
    assert stats.duration == 0.0
    assert stats.pages_per_sec == 0.0
    assert stats.avg_page_time == 0.0
    assert stats.top_domains() == []
    assert stats.to_dict()["started_at"] is None


def test_counts_outcomes() -> None:
    stats, _ = make_stats()

    for event in (
        ok("https://a.com/1"),
        ok("https://a.com/2"),
        fail("https://a.com/3", 404, "PermanentError"),
        fail("https://b.org/", None, "RequestTimeoutError"),
        blocked("https://a.com/private"),
    ):
        stats.record(event)

    assert stats.total_pages == 4
    assert stats.successful == 2
    assert stats.failed == 2
    assert stats.blocked == 1
    assert stats.success_rate == 0.5


def test_blocked_pages_do_not_count_as_processed() -> None:
    stats, _ = make_stats()

    stats.record(blocked("https://a.com/x"))

    assert stats.total_pages == 0
    assert stats.status_codes == {}
    assert stats.top_domains() == []


def test_status_code_distribution_skips_missing_status() -> None:
    stats, _ = make_stats()

    stats.record(ok("https://a.com/1"))
    stats.record(ok("https://a.com/2"))
    stats.record(fail("https://a.com/3", 404, "PermanentError"))
    stats.record(fail("https://a.com/4", None, "NetworkError"))

    assert stats.status_codes == {200: 2, 404: 1}


def test_errors_by_type() -> None:
    stats, _ = make_stats()

    stats.record(fail("https://a.com/1", None, "RequestTimeoutError"))
    stats.record(fail("https://a.com/2", None, "RequestTimeoutError"))
    stats.record(fail("https://a.com/3", 404, "PermanentError"))

    assert stats.errors_by_type == {"RequestTimeoutError": 2, "PermanentError": 1}


def test_top_domains_sorted_and_limited() -> None:
    stats, _ = make_stats()
    for i in range(3):
        stats.record(ok(f"https://a.com/{i}"))
    stats.record(fail("https://b.org/", 500, "ServerError"))
    stats.record(ok("https://c.net/"))
    stats.record(ok("https://c.net/2"))

    assert stats.top_domains() == [("a.com", 3), ("c.net", 2), ("b.org", 1)]
    assert stats.top_domains(2) == [("a.com", 3), ("c.net", 2)]
    with pytest.raises(ValueError):
        stats.top_domains(0)


def test_duration_and_speed() -> None:
    stats, clock = make_stats()

    stats.start()
    stats.record(ok("https://a.com/1", elapsed=0.5))
    clock.now += 2.0
    assert stats.duration == 2.0  # still running: measured up to now
    stats.record(ok("https://a.com/2", elapsed=1.5))
    clock.now += 2.0
    stats.finish()
    clock.now += 100.0

    assert stats.duration == 4.0  # frozen after finish
    assert stats.pages_per_sec == 0.5
    assert stats.avg_page_time == 1.0
    assert stats.started_at == T0
    assert stats.finished_at == T0 + timedelta(seconds=4)


def test_finish_before_start_is_an_error() -> None:
    stats, _ = make_stats()

    with pytest.raises(RuntimeError):
        stats.finish()


def test_restart_resets_time_and_counters() -> None:
    stats, clock = make_stats()
    stats.start()
    stats.record(ok("https://a.com/1"))
    stats.record(fail("https://a.com/2", 404, "PermanentError"))
    stats.record(blocked("https://a.com/3"))
    clock.now += 10.0
    stats.finish()

    stats.start()
    stats.record(ok("https://b.org/1"))
    clock.now += 2.0

    assert stats.finished_at is None
    assert stats.duration == 2.0
    assert stats.total_pages == stats.successful == 1
    assert stats.failed == stats.blocked == 0
    assert stats.status_codes == {200: 1}
    assert stats.errors_by_type == {}
    assert stats.top_domains() == [("b.org", 1)]
    assert stats.avg_page_time == 0.5
    assert stats.pages_per_sec == 0.5


def test_to_dict_is_json_round_trip_stable() -> None:
    stats, clock = make_stats()
    stats.start()
    stats.record(ok("https://a.com/1"))
    stats.record(fail("https://a.com/2", 404, "PermanentError"))
    clock.now += 2.0
    stats.finish()

    data = stats.to_dict()

    assert json.loads(json.dumps(data)) == data
    assert data["total_pages"] == 2
    assert data["successful"] == 1
    assert data["failed"] == 1
    assert data["status_codes"] == {"200": 1, "404": 1}
    assert data["top_domains"] == [{"domain": "a.com", "pages": 2}]
    assert data["started_at"] == "2026-12-24T12:00:00+00:00"
    assert data["duration_sec"] == 2.0
    assert data["pages_per_sec"] == 1.0
