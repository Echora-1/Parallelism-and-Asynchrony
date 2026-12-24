import time
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import TypedDict
from urllib.parse import urlparse

from crawler.client import PageEvent, PageOutcome

DEFAULT_TOP_DOMAINS = 10


class DomainCount(TypedDict):
    domain: str
    pages: int


class StatsDict(TypedDict):
    total_pages: int
    successful: int
    failed: int
    blocked: int
    success_rate: float
    started_at: str | None
    finished_at: str | None
    duration_sec: float
    pages_per_sec: float
    avg_page_time_sec: float
    status_codes: dict[str, int]
    top_domains: list[DomainCount]
    errors_by_type: dict[str, int]


class CrawlerStats:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._clock = clock
        self._wall_clock = wall_clock
        self._started: float | None = None
        self._finished: float | None = None
        self._started_at: datetime | None = None
        self._finished_at: datetime | None = None
        self._reset_counters()

    def _reset_counters(self) -> None:
        self._successful = 0
        self._failed = 0
        self._blocked = 0
        self._page_time = 0.0
        self._status_codes: Counter[int] = Counter()
        self._domains: Counter[str] = Counter()
        self._errors_by_type: Counter[str] = Counter()

    def start(self) -> None:
        # A new run starts from zero: keeping old counters with a fresh start time
        # would mix two crawls and inflate pages_per_sec.
        self._reset_counters()
        self._started = self._clock()
        self._started_at = self._wall_clock()
        self._finished = self._finished_at = None

    def finish(self) -> None:
        if self._started is None:
            raise RuntimeError("finish() called before start()")
        self._finished = self._clock()
        self._finished_at = self._wall_clock()

    def record(self, event: PageEvent) -> None:
        if event.outcome is PageOutcome.BLOCKED:
            # Not a processed page: the crawler does not spend max_pages budget on it
            # either, so counting it here would make the two disagree.
            self._blocked += 1
            return

        if event.outcome is PageOutcome.SUCCESS:
            self._successful += 1
        else:
            self._failed += 1
            if event.error_type is not None:
                self._errors_by_type[event.error_type] += 1
        if event.status is not None:
            self._status_codes[event.status] += 1
        self._domains[urlparse(event.url).hostname or "?"] += 1
        self._page_time += event.elapsed

    @property
    def total_pages(self) -> int:
        return self._successful + self._failed

    @property
    def successful(self) -> int:
        return self._successful

    @property
    def failed(self) -> int:
        return self._failed

    @property
    def blocked(self) -> int:
        return self._blocked

    @property
    def success_rate(self) -> float:
        return self._successful / self.total_pages if self.total_pages else 0.0

    @property
    def duration(self) -> float:
        if self._started is None:
            return 0.0
        end = self._finished if self._finished is not None else self._clock()
        return end - self._started

    @property
    def pages_per_sec(self) -> float:
        duration = self.duration
        return self.total_pages / duration if duration > 0 else 0.0

    @property
    def avg_page_time(self) -> float:
        return self._page_time / self.total_pages if self.total_pages else 0.0

    @property
    def status_codes(self) -> Mapping[int, int]:
        return self._status_codes

    @property
    def errors_by_type(self) -> Mapping[str, int]:
        return self._errors_by_type

    @property
    def started_at(self) -> datetime | None:
        return self._started_at

    @property
    def finished_at(self) -> datetime | None:
        return self._finished_at

    def top_domains(self, n: int = DEFAULT_TOP_DOMAINS) -> list[tuple[str, int]]:
        if n < 1:
            raise ValueError(f"n must be >= 1, got {n}")
        return self._domains.most_common(n)

    def to_dict(self, top_domains: int = DEFAULT_TOP_DOMAINS) -> StatsDict:
        return {
            "total_pages": self.total_pages,
            "successful": self.successful,
            "failed": self.failed,
            "blocked": self.blocked,
            "success_rate": round(self.success_rate, 4),
            "started_at": _iso(self._started_at),
            "finished_at": _iso(self._finished_at),
            "duration_sec": round(self.duration, 3),
            "pages_per_sec": round(self.pages_per_sec, 3),
            "avg_page_time_sec": round(self.avg_page_time, 3),
            # JSON object keys are always strings: converting here keeps to_dict()
            # identical to what a JSON round trip gives back.
            "status_codes": {str(code): n for code, n in sorted(self._status_codes.items())},
            "top_domains": [
                {"domain": domain, "pages": pages}
                for domain, pages in self.top_domains(top_domains)
            ],
            "errors_by_type": dict(self._errors_by_type.most_common()),
        }


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat(timespec="seconds") if moment is not None else None
