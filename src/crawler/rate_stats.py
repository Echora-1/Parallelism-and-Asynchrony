import math
from collections import deque


class RateStats:
    def __init__(self, window: float = 10.0) -> None:
        if not (math.isfinite(window) and window > 0):
            raise ValueError(f"window must be a positive finite number, got {window!r}")
        self._window = window
        self._recent: deque[float] = deque()
        self._first: float | None = None
        self._total_requests = 0
        self._blocked_urls: list[str] = []

    def record_request(self, at: float) -> None:
        if not math.isfinite(at):
            raise ValueError(f"timestamp must be finite, got {at!r}")
        if self._recent and at < self._recent[-1]:
            raise ValueError(
                f"timestamps must be non-decreasing, got {at} after {self._recent[-1]}"
            )

        if self._first is None:
            self._first = at
        self._total_requests += 1
        self._recent.append(at)
        cutoff = at - self._window
        while self._recent[0] < cutoff:
            self._recent.popleft()

    def record_blocked(self, url: str) -> None:
        self._blocked_urls.append(url)

    @property
    def total_requests(self) -> int:
        return self._total_requests

    @property
    def blocked_count(self) -> int:
        return len(self._blocked_urls)

    @property
    def blocked_urls(self) -> tuple[str, ...]:
        return tuple(self._blocked_urls)

    @property
    def avg_interval(self) -> float:
        if self._first is None:
            return 0.0
        return _avg_interval(self._first, self._recent[-1], self._total_requests)

    @property
    def requests_per_sec(self) -> float:
        return _rate(self.avg_interval)

    @property
    def current_requests_per_sec(self) -> float:
        if not self._recent:
            return 0.0
        return _rate(_avg_interval(self._recent[0], self._recent[-1], len(self._recent)))


def _avg_interval(first: float, last: float, count: int) -> float:
    return (last - first) / (count - 1) if count > 1 else 0.0


def _rate(interval: float) -> float:
    return 1.0 / interval if interval > 0 else 0.0
