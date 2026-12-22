import asyncio
import random
from typing import Any

import pytest

from crawler.errors import (
    CrawlerError,
    NetworkError,
    ParseError,
    PermanentError,
    RateLimitedError,
    ServerError,
    TransientError,
)
from crawler.retry import (
    DEFAULT_RETRY_ON,
    GiveUpEvent,
    RetryEvent,
    RetryPolicy,
    RetryStrategy,
    SuccessEvent,
    default_policies,
)

URL = "https://example.com/"


class FakeSleep:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class Flaky:
    def __init__(self, *errors: CrawlerError, result: str = "ok") -> None:
        self.errors = list(errors)
        self.result = result
        self.calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return self.result


def make(sleep: FakeSleep, **kwargs: Any) -> RetryStrategy:
    return RetryStrategy(sleep=sleep, **kwargs)


async def test_returns_result_without_retry() -> None:
    sleep = FakeSleep()
    func = Flaky()

    assert await make(sleep).execute_with_retry(func) == "ok"
    assert func.calls == 1
    assert sleep.delays == []


async def test_passes_args_and_kwargs() -> None:
    async def fetch(url: str, *, suffix: str) -> str:
        return url + suffix

    result = await make(FakeSleep()).execute_with_retry(fetch, URL, suffix="x")

    assert result == URL + "x"


async def test_retries_timeout_then_succeeds() -> None:
    sleep = FakeSleep()
    func = Flaky(TransientError(URL, "Timeout"), TransientError(URL, "Timeout"))

    assert await make(sleep).execute_with_retry(func) == "ok"
    assert func.calls == 3


async def test_retries_503_then_succeeds() -> None:
    func = Flaky(TransientError(URL, "HTTP 503", status=503))

    assert await make(FakeSleep()).execute_with_retry(func) == "ok"
    assert func.calls == 2


async def test_retries_network_error() -> None:
    func = Flaky(NetworkError(URL, "refused"))

    assert await make(FakeSleep()).execute_with_retry(func) == "ok"
    assert func.calls == 2


async def test_404_is_not_retried() -> None:
    sleep = FakeSleep()
    error = PermanentError(URL, "HTTP 404", status=404)
    func = Flaky(error)

    with pytest.raises(PermanentError) as info:
        await make(sleep).execute_with_retry(func)

    assert info.value is error
    assert func.calls == 1
    assert sleep.delays == []


async def test_parse_error_is_not_retried_by_default() -> None:
    func = Flaky(ParseError(URL, "bad html"))

    with pytest.raises(ParseError):
        await make(FakeSleep()).execute_with_retry(func)
    assert func.calls == 1


async def test_exponential_backoff_delays() -> None:
    sleep = FakeSleep()
    func = Flaky(*(TransientError(URL) for _ in range(3)))
    strategy = make(sleep, max_retries=3, backoff_factor=2.0, base_delay=0.5)

    await strategy.execute_with_retry(func)

    assert sleep.delays == [0.5, 1.0, 2.0]


async def test_gives_up_after_max_retries() -> None:
    sleep = FakeSleep()
    errors = [TransientError(URL, f"try {i}") for i in range(5)]
    func = Flaky(*errors)

    with pytest.raises(TransientError) as info:
        await make(sleep, max_retries=2).execute_with_retry(func)

    assert info.value is errors[2]
    assert func.calls == 3
    assert len(sleep.delays) == 2


async def test_zero_retries_means_single_attempt() -> None:
    func = Flaky(TransientError(URL))

    with pytest.raises(TransientError):
        await make(FakeSleep(), max_retries=0).execute_with_retry(func)
    assert func.calls == 1


async def test_retry_after_overrides_short_backoff() -> None:
    sleep = FakeSleep()
    func = Flaky(TransientError(URL, status=503, retry_after=5.0))

    await make(sleep, base_delay=0.5).execute_with_retry(func)

    assert sleep.delays == [5.0]


async def test_rate_limited_uses_longer_delay_by_default() -> None:
    sleep = FakeSleep()
    func = Flaky(RateLimitedError(URL, status=429))

    await make(sleep, base_delay=0.5).execute_with_retry(func)

    assert sleep.delays == [2.0]


async def test_server_error_has_limited_retries_by_default() -> None:
    func = Flaky(ServerError(URL, status=500), ServerError(URL, status=500))

    with pytest.raises(ServerError):
        await make(FakeSleep(), max_retries=3).execute_with_retry(func)
    assert func.calls == 2


async def test_custom_policy_for_specific_type_wins_over_parent() -> None:
    sleep = FakeSleep()
    policies = {
        TransientError: RetryPolicy(max_retries=5, base_delay=1.0),
        RateLimitedError: RetryPolicy(max_retries=1, base_delay=10.0),
    }
    strategy = make(sleep, policies=policies)
    func = Flaky(RateLimitedError(URL), RateLimitedError(URL))

    with pytest.raises(RateLimitedError):
        await strategy.execute_with_retry(func)

    assert func.calls == 2
    assert sleep.delays == [10.0]


async def test_subclass_without_own_policy_uses_parent_policy() -> None:
    strategy = make(FakeSleep(), policies={TransientError: RetryPolicy(base_delay=3.0)})

    assert strategy.policy_for(ServerError) == RetryPolicy(base_delay=3.0)


async def test_empty_policies_disable_defaults() -> None:
    strategy = make(FakeSleep(), policies={})

    assert strategy.policy_for(ServerError) is strategy.default_policy
    assert strategy.policy_for(RateLimitedError) is strategy.default_policy


async def test_attempt_counter_is_shared_across_error_types() -> None:
    func = Flaky(TransientError(URL, status=503), ServerError(URL, status=500))

    with pytest.raises(ServerError):
        await make(FakeSleep(), max_retries=3).execute_with_retry(func)
    assert func.calls == 2


async def test_retry_on_limits_retried_types() -> None:
    func = Flaky(NetworkError(URL))

    with pytest.raises(NetworkError):
        await make(FakeSleep(), retry_on=[TransientError]).execute_with_retry(func)
    assert func.calls == 1


async def test_empty_retry_on_never_retries() -> None:
    func = Flaky(TransientError(URL))

    with pytest.raises(TransientError):
        await make(FakeSleep(), retry_on=[]).execute_with_retry(func)
    assert func.calls == 1


async def test_non_crawler_error_propagates_without_retry() -> None:
    calls = 0

    async def buggy() -> str:
        nonlocal calls
        calls += 1
        raise ValueError("bug")

    with pytest.raises(ValueError, match="bug"):
        await make(FakeSleep()).execute_with_retry(buggy)
    assert calls == 1


async def test_cancellation_during_backoff_propagates() -> None:
    func = Flaky(TransientError(URL))
    strategy = RetryStrategy(base_delay=10.0)
    task = asyncio.create_task(strategy.execute_with_retry(func))
    await asyncio.sleep(0.01)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert func.calls == 1


async def test_cancelled_error_from_func_is_not_retried() -> None:
    calls = 0

    async def cancelled() -> str:
        nonlocal calls
        calls += 1
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await make(FakeSleep()).execute_with_retry(cancelled)
    assert calls == 1


async def test_cause_is_preserved_on_give_up() -> None:
    original = OSError("refused")

    async def fails() -> str:
        raise NetworkError(URL, "refused") from original

    with pytest.raises(NetworkError) as info:
        await make(FakeSleep(), max_retries=1).execute_with_retry(fails)
    assert info.value.__cause__ is original


async def test_rejects_coroutine_object() -> None:
    func = Flaky()
    coro = func()
    strategy = make(FakeSleep())

    with pytest.raises(TypeError, match="coroutine function"):
        await strategy.execute_with_retry(coro)  # type: ignore[arg-type]
    coro.close()


async def test_hooks_receive_events() -> None:
    retries: list[RetryEvent] = []
    giveups: list[GiveUpEvent] = []
    successes: list[SuccessEvent] = []
    clock = FakeClock()
    sleep_calls: list[float] = []

    async def sleep(delay: float) -> None:
        sleep_calls.append(delay)
        clock.now += delay

    first = TransientError(URL, "Timeout")
    strategy = RetryStrategy(
        base_delay=1.0,
        policies={},
        on_retry=retries.append,
        on_giveup=giveups.append,
        on_success=successes.append,
        sleep=sleep,
        clock=clock,
    )

    await strategy.execute_with_retry(Flaky(first, TransientError(URL)))

    assert retries == [
        RetryEvent(first, retry=1, max_retries=3, delay=1.0),
        RetryEvent(retries[1].error, retry=2, max_retries=3, delay=2.0),
    ]
    assert giveups == []
    assert successes == [SuccessEvent(attempts=3, elapsed=3.0, retry_time=3.0)]


async def test_success_hook_on_first_try_reports_one_attempt() -> None:
    successes: list[SuccessEvent] = []
    strategy = make(FakeSleep(), on_success=successes.append, clock=FakeClock())

    await strategy.execute_with_retry(Flaky())

    assert successes == [SuccessEvent(attempts=1, elapsed=0.0)]


async def test_giveup_hook_for_non_retryable_error() -> None:
    giveups: list[GiveUpEvent] = []
    error = PermanentError(URL, status=404)

    with pytest.raises(PermanentError):
        await make(FakeSleep(), on_giveup=giveups.append).execute_with_retry(Flaky(error))

    assert giveups == [GiveUpEvent(error, attempts=1, exhausted=False)]


async def test_giveup_hook_when_retries_exhausted() -> None:
    giveups: list[GiveUpEvent] = []
    last = TransientError(URL, "last")

    with pytest.raises(TransientError):
        await make(
            FakeSleep(), max_retries=1, on_giveup=giveups.append, clock=FakeClock()
        ).execute_with_retry(Flaky(TransientError(URL), last))

    assert giveups == [GiveUpEvent(last, attempts=2, exhausted=True, retry_time=0.0)]


async def jittered_delays(seed: int) -> list[float]:
    sleep = FakeSleep()
    strategy = make(sleep, jitter=1.0, rng=random.Random(seed))
    await strategy.execute_with_retry(Flaky(TransientError(URL), TransientError(URL)))
    return sleep.delays


async def test_jitter_uses_injected_rng() -> None:
    first = await jittered_delays(1)

    assert first == await jittered_delays(1)
    assert 0.5 <= first[0] <= 1.5


def test_default_retry_on() -> None:
    assert RetryStrategy().retry_on == DEFAULT_RETRY_ON == (TransientError, NetworkError)


def test_default_policies_derive_from_base() -> None:
    base = RetryPolicy(max_retries=5, base_delay=1.0)

    policies = default_policies(base)

    assert policies[RateLimitedError].base_delay == 4.0
    assert policies[RateLimitedError].max_retries == 5
    assert policies[ServerError].max_retries == 1
    assert policies[ServerError].base_delay == 1.0


def test_rejects_permanent_error_in_retry_on() -> None:
    class Gone(PermanentError):
        pass

    with pytest.raises(ValueError, match="permanent"):
        RetryStrategy(retry_on=[PermanentError])
    with pytest.raises(ValueError, match="Gone"):
        RetryStrategy(retry_on=[Gone])


@pytest.mark.parametrize("bad", [ValueError, "TransientError", TransientError(URL)])
def test_rejects_non_crawler_error_in_retry_on(bad: Any) -> None:
    with pytest.raises(TypeError, match="retry_on"):
        RetryStrategy(retry_on=[bad])


def test_rejects_non_crawler_error_in_policies() -> None:
    with pytest.raises(TypeError, match="policies"):
        RetryStrategy(policies={ValueError: RetryPolicy()})  # type: ignore[dict-item]


def test_rejects_bad_default_policy_values() -> None:
    with pytest.raises(ValueError, match="max_retries"):
        RetryStrategy(max_retries=-1)
    with pytest.raises(ValueError, match="backoff_factor"):
        RetryStrategy(backoff_factor=0.5)


async def test_retry_time_counts_from_first_failure_to_outcome() -> None:
    clock = FakeClock()
    giveups: list[GiveUpEvent] = []

    async def slow_fail() -> str:
        clock.now += 0.5
        raise TransientError(URL)

    async def sleep(delay: float) -> None:
        clock.now += delay

    strategy = RetryStrategy(
        max_retries=2,
        base_delay=1.0,
        policies={},
        on_giveup=giveups.append,
        sleep=sleep,
        clock=clock,
    )

    with pytest.raises(TransientError):
        await strategy.execute_with_retry(slow_fail)

    # first attempt (0.5) is not retry time; then 1.0 + 0.5 + 2.0 + 0.5
    assert giveups[0].retry_time == 4.0


async def test_with_hooks_adds_hooks_without_touching_the_original() -> None:
    own: list[str] = []
    extra: list[str] = []
    original = make(
        FakeSleep(),
        on_retry=lambda e: own.append("retry"),
        on_success=lambda e: own.append("success"),
    )

    hooked = original.with_hooks(
        on_retry=lambda e: extra.append("retry"),
        on_giveup=lambda e: extra.append("giveup"),
        on_success=lambda e: extra.append("success"),
    )
    await hooked.execute_with_retry(Flaky(TransientError(URL)))

    assert own == ["retry", "success"]
    assert extra == ["retry", "success"]

    own.clear()
    extra.clear()
    await original.execute_with_retry(Flaky(TransientError(URL)))

    assert own == ["retry", "success"]
    assert extra == []


async def test_with_hooks_keeps_settings() -> None:
    sleep = FakeSleep()
    hooked = make(sleep, base_delay=0.25, retry_on=[NetworkError]).with_hooks()

    with pytest.raises(TransientError):
        await hooked.execute_with_retry(Flaky(TransientError(URL)))
    await hooked.execute_with_retry(Flaky(NetworkError(URL)))

    assert hooked.retry_on == (NetworkError,)
    assert sleep.delays == [0.25]
