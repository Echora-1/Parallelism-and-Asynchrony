import json

import pytest

from crawler.error_stats import ErrorRecord, ErrorStats
from crawler.errors import (
    CrawlerError,
    NetworkError,
    ParseError,
    PermanentError,
    RequestTimeoutError,
    ServerError,
    TransientError,
)
from crawler.retry import GiveUpEvent, RetryEvent, RetryStrategy, SuccessEvent

URL = "https://example.com/a"
OTHER = "https://example.com/b"


def retry(error: CrawlerError, n: int = 1) -> RetryEvent:
    return RetryEvent(error, retry=n, max_retries=3, delay=0.5)


def test_starts_empty() -> None:
    stats = ErrorStats()

    assert stats.total_errors == 0
    assert stats.retries == 0
    assert stats.successful_retries == 0
    assert stats.avg_retry_time == 0.0
    assert stats.failures == {}
    assert stats.permanent_failures == []


def test_counts_every_failed_attempt_by_type() -> None:
    stats = ErrorStats()

    stats.record_retry(retry(RequestTimeoutError(URL, "Timeout")))
    stats.record_retry(retry(RequestTimeoutError(URL, "Timeout"), 2))
    stats.record_giveup(GiveUpEvent(NetworkError(URL, "refused"), attempts=3, exhausted=True))

    assert stats.errors_by_type == {"RequestTimeoutError": 2, "NetworkError": 1}
    assert stats.total_errors == 3


def test_retry_count_and_average_time() -> None:
    stats = ErrorStats()

    stats.record_retry(retry(TransientError(URL)))
    stats.record_retry(retry(TransientError(URL), 2))
    stats.record_success(SuccessEvent(attempts=3, elapsed=3.5, retry_time=3.0))
    stats.record_retry(retry(TransientError(OTHER)))
    stats.record_giveup(GiveUpEvent(TransientError(OTHER), 2, exhausted=True, retry_time=1.5))

    assert stats.retries == 3
    assert stats.total_retry_time == 4.5
    assert stats.avg_retry_time == 1.5


def test_successful_retries_count_only_requests_that_needed_a_retry() -> None:
    stats = ErrorStats()

    stats.record_success(SuccessEvent(attempts=1, elapsed=0.1))
    stats.record_success(SuccessEvent(attempts=2, elapsed=1.1, retry_time=1.0))
    stats.record_success(SuccessEvent(attempts=4, elapsed=7.0, retry_time=6.9))

    assert stats.successful_retries == 2


def test_permanent_failures_list_only_permanent_errors() -> None:
    stats = ErrorStats()

    stats.record_giveup(GiveUpEvent(PermanentError(URL, status=404), 1, exhausted=False))
    stats.record_giveup(GiveUpEvent(ServerError(OTHER, status=500), 2, exhausted=True))
    stats.record_giveup(GiveUpEvent(ParseError("https://x.test/", "bad"), 1, exhausted=False))

    assert stats.permanent_failures == [URL]
    assert set(stats.failures) == {URL, OTHER, "https://x.test/"}


def test_failure_record_keeps_error_details() -> None:
    stats = ErrorStats()
    error = PermanentError(URL, "HTTP 403 Forbidden", status=403)

    stats.record_giveup(GiveUpEvent(error, attempts=1, exhausted=False))

    assert stats.failures[URL] == ErrorRecord(
        url=URL,
        error_type="PermanentError",
        message=f"HTTP 403 Forbidden for {URL}",
        status=403,
        attempts=1,
        permanent=True,
    )


@pytest.mark.parametrize(
    ("error", "permanent"),
    [
        (PermanentError(URL, status=404), True),
        (TransientError(URL, status=503), False),
        (NetworkError(URL), False),
        (ParseError(URL), False),
    ],
)
def test_record_from_error_marks_permanence(error: CrawlerError, permanent: bool) -> None:
    assert ErrorRecord.from_error(error, attempts=1).permanent is permanent


def test_to_dict_is_json_serializable() -> None:
    stats = ErrorStats()
    stats.record_retry(retry(TransientError(URL, status=503)))
    stats.record_success(SuccessEvent(attempts=2, elapsed=1.0, retry_time=0.6))
    stats.record_giveup(GiveUpEvent(PermanentError(OTHER, status=404), 1, exhausted=False))

    report = json.loads(json.dumps(stats.to_dict()))

    assert report["total_errors"] == 2
    assert report["errors_by_type"] == {"TransientError": 1, "PermanentError": 1}
    assert report["retries"] == 1
    assert report["successful_retries"] == 1
    assert report["avg_retry_time"] == 0.6
    assert report["permanent_failures"] == [OTHER]
    assert report["failures"][0]["status"] == 404


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_stats_wired_to_retry_strategy() -> None:
    stats = ErrorStats()
    clock = FakeClock()

    async def sleep(delay: float) -> None:
        clock.now += delay

    strategy = RetryStrategy(
        max_retries=3,
        base_delay=1.0,
        policies={},
        on_retry=stats.record_retry,
        on_giveup=stats.record_giveup,
        on_success=stats.record_success,
        sleep=sleep,
        clock=clock,
    )
    outcomes: dict[str, list[CrawlerError]] = {
        URL: [TransientError(URL, status=503), RequestTimeoutError(URL, "Timeout")],
        OTHER: [PermanentError(OTHER, status=404)],
    }

    async def fetch(url: str) -> str:
        if outcomes[url]:
            raise outcomes[url].pop(0)
        return "ok"

    assert await strategy.execute_with_retry(fetch, URL) == "ok"
    with pytest.raises(PermanentError):
        await strategy.execute_with_retry(fetch, OTHER)

    assert stats.errors_by_type == {
        "TransientError": 1,
        "RequestTimeoutError": 1,
        "PermanentError": 1,
    }
    assert stats.retries == 2
    assert stats.successful_retries == 1
    assert stats.avg_retry_time == 1.5
    assert stats.permanent_failures == [OTHER]
