from collections.abc import Generator
from contextlib import contextmanager

import aiohttp

from crawler.delays import require_growth_factor
from crawler.errors import RequestTimeoutError
from crawler.retry import RetryPolicy


def scale_timeout(timeout: aiohttp.ClientTimeout, factor: float) -> aiohttp.ClientTimeout:
    require_growth_factor("factor", factor)
    return aiohttp.ClientTimeout(
        total=_scale(timeout.total, factor),
        connect=_scale(timeout.connect, factor),
        sock_read=_scale(timeout.sock_read, factor),
        sock_connect=_scale(timeout.sock_connect, factor),
        ceil_threshold=timeout.ceil_threshold,
    )


class TimeoutEscalator:
    def __init__(self, base: aiohttp.ClientTimeout, policy: RetryPolicy) -> None:
        self._base = base
        self._policy = policy
        self._timeouts_seen = 0

    @property
    def timeouts_seen(self) -> int:
        return self._timeouts_seen

    @property
    def current(self) -> aiohttp.ClientTimeout:
        return scale_timeout(self._base, self._policy.timeout_scale(self._timeouts_seen))

    @contextmanager
    def track(self) -> Generator[aiohttp.ClientTimeout, None, None]:
        try:
            yield self.current
        except (RequestTimeoutError, TimeoutError):
            # Only a timeout says "the request needed more time". Growing the timeout
            # after a 503 or a refused connection would just make the next failure slower.
            self._timeouts_seen += 1
            raise


def _scale(value: float | None, factor: float) -> float | None:
    return None if value is None else value * factor
