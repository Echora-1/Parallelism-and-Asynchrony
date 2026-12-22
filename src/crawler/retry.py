import asyncio
import copy
import inspect
import random
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace

from crawler.delays import backoff, jittered, require_growth_factor, require_non_negative
from crawler.errors import (
    CrawlerError,
    NetworkError,
    PermanentError,
    RateLimitedError,
    ServerError,
    TransientError,
)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_retries: int = 3
    base_delay: float = 0.5
    backoff_factor: float = 2.0
    max_delay: float = 30.0
    jitter: float = 0.0
    timeout_factor: float = 1.0

    def __post_init__(self) -> None:
        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int):
            raise TypeError(f"max_retries must be an int, got {self.max_retries!r}")
        if self.max_retries < 0:
            raise ValueError(f"max_retries must be >= 0, got {self.max_retries}")
        require_non_negative("base_delay", self.base_delay)
        require_non_negative("max_delay", self.max_delay)
        require_non_negative("jitter", self.jitter)
        require_growth_factor("backoff_factor", self.backoff_factor)
        require_growth_factor("timeout_factor", self.timeout_factor)

    def should_retry(self, attempt: int) -> bool:
        _require_attempt(attempt)
        return attempt < self.max_retries

    def delay(
        self,
        attempt: int,
        retry_after: float | None = None,
        rng: random.Random | None = None,
    ) -> float:
        _require_attempt(attempt)
        delay = backoff(attempt, self.base_delay, self.max_delay, self.backoff_factor)
        delay = jittered(delay, self.jitter, rng)
        if retry_after is not None:
            delay = max(delay, retry_after)
        return min(delay, self.max_delay)

    def timeout_scale(self, attempt: int) -> float:
        _require_attempt(attempt)
        return float(self.timeout_factor**attempt)


def _require_attempt(attempt: int) -> None:
    if attempt < 0:
        raise ValueError(f"attempt must be >= 0, got {attempt}")


@dataclass(frozen=True, slots=True)
class RetryEvent:
    error: CrawlerError
    retry: int
    max_retries: int
    delay: float


@dataclass(frozen=True, slots=True)
class GiveUpEvent:
    error: CrawlerError
    attempts: int
    exhausted: bool
    retry_time: float = 0.0


@dataclass(frozen=True, slots=True)
class SuccessEvent:
    attempts: int
    elapsed: float
    retry_time: float = 0.0


type RetryHook = Callable[[RetryEvent], None]
type GiveUpHook = Callable[[GiveUpEvent], None]
type SuccessHook = Callable[[SuccessEvent], None]
type Sleep = Callable[[float], Awaitable[None]]

DEFAULT_RETRY_ON: tuple[type[CrawlerError], ...] = (TransientError, NetworkError)
DEFAULT_TIMEOUT_FACTOR = 1.5
RATE_LIMIT_DELAY_MULTIPLIER = 4.0
SERVER_ERROR_MAX_RETRIES = 1


def default_policies(base: RetryPolicy) -> dict[type[CrawlerError], RetryPolicy]:
    return {
        RateLimitedError: replace(base, base_delay=base.base_delay * RATE_LIMIT_DELAY_MULTIPLIER),
        ServerError: replace(base, max_retries=min(base.max_retries, SERVER_ERROR_MAX_RETRIES)),
    }


class RetryStrategy:
    def __init__(
        self,
        max_retries: int = 3,
        backoff_factor: float = 2.0,
        retry_on: Iterable[type[CrawlerError]] | None = None,
        *,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        jitter: float = 0.0,
        timeout_factor: float = DEFAULT_TIMEOUT_FACTOR,
        policies: Mapping[type[CrawlerError], RetryPolicy] | None = None,
        on_retry: RetryHook | None = None,
        on_giveup: GiveUpHook | None = None,
        on_success: SuccessHook | None = None,
        sleep: Sleep = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self._default = RetryPolicy(
            max_retries=max_retries,
            base_delay=base_delay,
            backoff_factor=backoff_factor,
            max_delay=max_delay,
            jitter=jitter,
            timeout_factor=timeout_factor,
        )
        self._retry_on = _validate_retry_on(DEFAULT_RETRY_ON if retry_on is None else retry_on)
        self._policies = dict(default_policies(self._default) if policies is None else policies)
        for error_type in self._policies:
            _require_crawler_error_type("policies", error_type)
        self._on_retry = on_retry
        self._on_giveup = on_giveup
        self._on_success = on_success
        self._sleep = sleep
        self._clock = clock
        self._rng = rng

    @property
    def retry_on(self) -> tuple[type[CrawlerError], ...]:
        return self._retry_on

    @property
    def default_policy(self) -> RetryPolicy:
        return self._default

    def policy_for(self, error_type: type[CrawlerError]) -> RetryPolicy:
        for cls in error_type.__mro__:
            policy = self._policies.get(cls)
            if policy is not None:
                return policy
        return self._default

    def is_retryable(self, error: CrawlerError) -> bool:
        return isinstance(error, self._retry_on)

    def with_hooks(
        self,
        *,
        on_retry: RetryHook | None = None,
        on_giveup: GiveUpHook | None = None,
        on_success: SuccessHook | None = None,
    ) -> "RetryStrategy":
        clone = copy.copy(self)
        clone._on_retry = _chain(self._on_retry, on_retry)
        clone._on_giveup = _chain(self._on_giveup, on_giveup)
        clone._on_success = _chain(self._on_success, on_success)
        return clone

    async def execute_with_retry[**P, T](
        self, func: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        if inspect.iscoroutine(func):
            raise TypeError(
                "execute_with_retry() needs a coroutine function, not a coroutine object: "
                "an awaited coroutine cannot be awaited again on retry"
            )
        started = self._clock()
        first_failure: float | None = None
        attempt = 0
        while True:
            try:
                result = await func(*args, **kwargs)
            except CrawlerError as error:
                now = self._clock()
                if first_failure is None:
                    first_failure = now
                delay = self._retry_delay(error, attempt, now - first_failure)
            else:
                if self._on_success is not None:
                    now = self._clock()
                    retry_time = 0.0 if first_failure is None else now - first_failure
                    self._on_success(SuccessEvent(attempt + 1, now - started, retry_time))
                return result
            # Sleep outside the except block: otherwise the handled error stays
            # attached as __context__ to anything raised during the sleep, e.g. a cancel.
            attempt += 1
            await self._sleep(delay)

    def _retry_delay(self, error: CrawlerError, attempt: int, retry_time: float) -> float:
        policy = self.policy_for(type(error))
        retryable = self.is_retryable(error)
        if not (retryable and policy.should_retry(attempt)):
            if self._on_giveup is not None:
                self._on_giveup(GiveUpEvent(error, attempt + 1, retryable, retry_time))
            raise error
        delay = policy.delay(attempt, error.retry_after, self._rng)
        if self._on_retry is not None:
            self._on_retry(RetryEvent(error, attempt + 1, policy.max_retries, delay))
        return delay


def _chain[E](
    first: Callable[[E], None] | None, second: Callable[[E], None] | None
) -> Callable[[E], None] | None:
    if first is None or second is None:
        return first or second

    def both(event: E) -> None:
        first(event)
        second(event)

    return both


def _validate_retry_on(
    retry_on: Iterable[type[CrawlerError]],
) -> tuple[type[CrawlerError], ...]:
    types = tuple(retry_on)
    for error_type in types:
        _require_crawler_error_type("retry_on", error_type)
        if issubclass(error_type, PermanentError):
            raise ValueError(
                f"retry_on must not contain permanent errors, got {error_type.__name__}"
            )
    return types


def _require_crawler_error_type(name: str, error_type: object) -> None:
    if not (isinstance(error_type, type) and issubclass(error_type, CrawlerError)):
        raise TypeError(f"{name} must contain CrawlerError subclasses, got {error_type!r}")
