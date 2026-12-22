import random
from dataclasses import dataclass

from crawler.delays import backoff, jittered, require_growth_factor, require_non_negative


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
