import asyncio
import logging
import math
from typing import Any

import pytest

from crawler.circuit_breaker import CircuitBreaker, CircuitState, is_domain_failure
from crawler.errors import (
    CircuitOpenError,
    CrawlerError,
    NetworkError,
    ParseError,
    PermanentError,
    RateLimitedError,
    RequestTimeoutError,
    ServerError,
    TransientError,
)
from crawler.retry import RetryStrategy

URL = "https://bad.example/page"
SAME_DOMAIN = "https://bad.example/other"
OTHER_DOMAIN = "https://good.example/"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(clock: FakeClock, **kwargs: Any) -> CircuitBreaker:
    options: dict[str, Any] = {"failure_threshold": 3, "window": 10.0, "recovery_timeout": 30.0}
    options.update(kwargs)
    return CircuitBreaker(clock=clock, **options)


def fail(breaker: CircuitBreaker, url: str = URL, times: int = 1) -> None:
    for _ in range(times):
        breaker.record_error(url, NetworkError(url, "refused"))


def open_circuit(breaker: CircuitBreaker) -> None:
    fail(breaker, times=3)
    assert breaker.state(URL) is CircuitState.OPEN


def test_unknown_domain_is_closed_and_allowed() -> None:
    breaker = make(FakeClock())

    breaker.before_request(URL)

    assert breaker.state(URL) is CircuitState.CLOSED
    assert breaker.states == {}


def test_stays_closed_below_threshold() -> None:
    breaker = make(FakeClock())

    fail(breaker, times=2)

    assert breaker.state(URL) is CircuitState.CLOSED
    breaker.before_request(URL)


def test_opens_at_threshold_and_blocks_the_whole_domain() -> None:
    breaker = make(FakeClock())

    fail(breaker, times=3)

    assert breaker.state(URL) is CircuitState.OPEN
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request(SAME_DOMAIN)
    assert info.value.url == SAME_DOMAIN
    assert info.value.domain == "bad.example"
    assert info.value.retry_after == 30.0


def test_other_domains_are_not_affected() -> None:
    breaker = make(FakeClock())

    open_circuit(breaker)

    breaker.before_request(OTHER_DOMAIN)
    assert breaker.state(OTHER_DOMAIN) is CircuitState.CLOSED


def test_failures_outside_window_are_forgotten() -> None:
    clock = FakeClock()
    breaker = make(clock)

    fail(breaker, times=2)
    clock.now += 10.0
    fail(breaker)

    assert breaker.state(URL) is CircuitState.CLOSED


def test_failures_inside_window_accumulate() -> None:
    clock = FakeClock()
    breaker = make(clock)

    for _ in range(3):
        fail(breaker)
        clock.now += 4.0

    assert breaker.state(URL) is CircuitState.OPEN


def test_successes_do_not_reset_the_window_while_closed() -> None:
    breaker = make(FakeClock())

    fail(breaker, times=2)
    breaker.record_success(URL)
    fail(breaker)

    assert breaker.state(URL) is CircuitState.OPEN


def test_retry_after_shrinks_while_open() -> None:
    clock = FakeClock()
    breaker = make(clock)
    open_circuit(breaker)

    clock.now += 12.0

    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request(URL)
    assert info.value.retry_after == 18.0


def test_half_open_after_recovery_timeout_allows_one_probe() -> None:
    clock = FakeClock()
    breaker = make(clock)
    open_circuit(breaker)
    clock.now += 30.0

    breaker.before_request(URL)

    assert breaker.state(URL) is CircuitState.HALF_OPEN
    with pytest.raises(CircuitOpenError):
        breaker.before_request(SAME_DOMAIN)


def test_successful_probe_closes_the_circuit() -> None:
    clock = FakeClock()
    breaker = make(clock)
    open_circuit(breaker)
    clock.now += 30.0
    breaker.before_request(URL)

    breaker.record_success(URL)

    assert breaker.state(URL) is CircuitState.CLOSED
    breaker.before_request(SAME_DOMAIN)
    breaker.before_request(SAME_DOMAIN)


def test_closing_starts_with_a_clean_window() -> None:
    clock = FakeClock()
    breaker = make(clock)
    open_circuit(breaker)
    clock.now += 30.0
    breaker.before_request(URL)
    breaker.record_success(URL)

    fail(breaker, times=2)

    assert breaker.state(URL) is CircuitState.CLOSED


def test_failed_probe_reopens_for_a_full_timeout() -> None:
    clock = FakeClock()
    breaker = make(clock)
    open_circuit(breaker)
    clock.now += 30.0
    breaker.before_request(URL)

    fail(breaker)

    assert breaker.state(URL) is CircuitState.OPEN
    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request(URL)
    assert info.value.retry_after == 30.0


def test_probe_answered_with_404_closes_the_circuit() -> None:
    clock = FakeClock()
    breaker = make(clock)
    open_circuit(breaker)
    clock.now += 30.0
    breaker.before_request(URL)

    breaker.record_error(URL, PermanentError(URL, status=404))

    assert breaker.state(URL) is CircuitState.CLOSED


@pytest.mark.parametrize(
    "error",
    [
        PermanentError(URL, status=404),
        PermanentError(URL, status=403),
        ParseError(URL, "bad html"),
    ],
)
def test_non_domain_errors_never_open_the_circuit(error: CrawlerError) -> None:
    breaker = make(FakeClock())

    for _ in range(10):
        breaker.record_error(URL, error)

    assert breaker.state(URL) is CircuitState.CLOSED


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (RequestTimeoutError(URL), True),
        (TransientError(URL, status=503), True),
        (RateLimitedError(URL, status=429), True),
        (ServerError(URL, status=500), True),
        (NetworkError(URL), True),
        (PermanentError(URL, status=404), False),
        (ParseError(URL), False),
        (CircuitOpenError(URL, "bad.example", 1.0), False),
    ],
)
def test_is_domain_failure(error: CrawlerError, expected: bool) -> None:
    assert is_domain_failure(error) is expected


def test_circuit_open_error_does_not_close_half_open_circuit() -> None:
    clock = FakeClock()
    breaker = make(clock)
    open_circuit(breaker)
    clock.now += 30.0
    breaker.before_request(URL)

    breaker.record_error(SAME_DOMAIN, CircuitOpenError(SAME_DOMAIN, "bad.example", 0.0))

    assert breaker.state(URL) is CircuitState.HALF_OPEN


def test_late_results_while_open_are_ignored() -> None:
    clock = FakeClock()
    breaker = make(clock)
    open_circuit(breaker)

    breaker.record_success(URL)
    fail(breaker, times=5)
    clock.now += 29.0

    with pytest.raises(CircuitOpenError) as info:
        breaker.before_request(URL)
    assert info.value.retry_after == 1.0


def test_guard_records_success() -> None:
    clock = FakeClock()
    breaker = make(clock)
    open_circuit(breaker)
    clock.now += 30.0

    with breaker.guard(URL):
        pass

    assert breaker.state(URL) is CircuitState.CLOSED


def test_guard_records_domain_failure_and_reraises() -> None:
    breaker = make(FakeClock(), failure_threshold=1)

    with pytest.raises(NetworkError), breaker.guard(URL):
        raise NetworkError(URL, "refused")

    assert breaker.state(URL) is CircuitState.OPEN


def test_guard_raises_before_running_the_block_when_open() -> None:
    breaker = make(FakeClock())
    open_circuit(breaker)
    ran = False

    with pytest.raises(CircuitOpenError), breaker.guard(URL):
        ran = True

    assert not ran


@pytest.mark.parametrize("exc", [asyncio.CancelledError(), ValueError("bug")])
def test_guard_releases_probe_on_cancel_or_bug(exc: BaseException) -> None:
    clock = FakeClock()
    breaker = make(clock)
    open_circuit(breaker)
    clock.now += 30.0

    with pytest.raises(type(exc)), breaker.guard(URL):
        raise exc

    assert breaker.state(URL) is CircuitState.HALF_OPEN
    breaker.before_request(URL)


def test_logs_state_transitions(caplog: pytest.LogCaptureFixture) -> None:
    clock = FakeClock()
    breaker = make(clock)

    with caplog.at_level(logging.INFO, logger="crawler.circuit_breaker"):
        open_circuit(breaker)
        clock.now += 30.0
        breaker.before_request(URL)
        breaker.record_success(URL)

    messages = [r.getMessage() for r in caplog.records]
    assert messages == [
        "Circuit closed -> open for bad.example: pausing requests for 30.0s",
        "Circuit open -> half_open for bad.example",
        "Circuit half_open -> closed for bad.example",
    ]


async def test_circuit_open_error_is_not_retried_by_default() -> None:
    breaker = make(FakeClock(), failure_threshold=2)
    calls = 0

    async def fetch() -> str:
        nonlocal calls
        calls += 1
        with breaker.guard(URL):
            raise NetworkError(URL, "refused")

    async def no_sleep(delay: float) -> None:
        pass

    strategy = RetryStrategy(max_retries=5, sleep=no_sleep)

    with pytest.raises(CircuitOpenError):
        await strategy.execute_with_retry(fetch)
    assert calls == 3


def test_rejects_bad_settings() -> None:
    with pytest.raises(ValueError, match="failure_threshold"):
        CircuitBreaker(failure_threshold=0)
    with pytest.raises(ValueError, match="window"):
        CircuitBreaker(window=0)
    with pytest.raises(ValueError, match="window"):
        CircuitBreaker(window=math.inf)
    with pytest.raises(ValueError, match="recovery_timeout"):
        CircuitBreaker(recovery_timeout=-1)


def test_rejects_url_without_host() -> None:
    with pytest.raises(ValueError, match="no host"):
        make(FakeClock()).before_request("not a url")
