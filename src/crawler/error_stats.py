from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Self

from crawler.errors import CrawlerError, PermanentError
from crawler.retry import GiveUpEvent, RetryEvent, SuccessEvent


@dataclass(frozen=True, slots=True)
class ErrorRecord:
    url: str
    error_type: str
    message: str
    status: int | None
    attempts: int
    permanent: bool

    @classmethod
    def from_error(cls, error: CrawlerError, attempts: int) -> Self:
        return cls(
            url=error.url,
            error_type=type(error).__name__,
            message=str(error),
            status=error.status,
            attempts=attempts,
            permanent=isinstance(error, PermanentError),
        )


class ErrorStats:
    def __init__(self) -> None:
        self._errors_by_type: Counter[str] = Counter()
        self._retries = 0
        self._successful_retries = 0
        self._retry_time = 0.0
        self._failures: dict[str, ErrorRecord] = {}

    @property
    def errors_by_type(self) -> Mapping[str, int]:
        return self._errors_by_type

    @property
    def total_errors(self) -> int:
        return self._errors_by_type.total()

    @property
    def retries(self) -> int:
        return self._retries

    @property
    def successful_retries(self) -> int:
        return self._successful_retries

    @property
    def total_retry_time(self) -> float:
        return self._retry_time

    @property
    def avg_retry_time(self) -> float:
        return self._retry_time / self._retries if self._retries else 0.0

    @property
    def failures(self) -> Mapping[str, ErrorRecord]:
        return self._failures

    @property
    def permanent_failures(self) -> list[str]:
        return [url for url, record in self._failures.items() if record.permanent]

    def record_retry(self, event: RetryEvent) -> None:
        self._count_error(event.error)
        self._retries += 1

    def record_giveup(self, event: GiveUpEvent) -> None:
        self._count_error(event.error)
        self._retry_time += event.retry_time
        self._failures[event.error.url] = ErrorRecord.from_error(event.error, event.attempts)

    def record_success(self, event: SuccessEvent) -> None:
        self._retry_time += event.retry_time
        if event.attempts > 1:
            self._successful_retries += 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_errors": self.total_errors,
            "errors_by_type": dict(self._errors_by_type.most_common()),
            "retries": self._retries,
            "successful_retries": self._successful_retries,
            "total_retry_time": round(self._retry_time, 3),
            "avg_retry_time": round(self.avg_retry_time, 3),
            "permanent_failures": self.permanent_failures,
            "failures": [asdict(record) for record in self._failures.values()],
        }

    def _count_error(self, error: CrawlerError) -> None:
        self._errors_by_type[type(error).__name__] += 1
