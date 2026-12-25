import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from types import TracebackType
from typing import Any, Self, TypedDict

from crawler.retry import RetryPolicy, Sleep
from crawler.storage.record import CrawlRecord, to_record
from crawler.storage.save_stats import SaveStats

logger = logging.getLogger(__name__)

DEFAULT_RETRY = RetryPolicy(max_retries=3, base_delay=0.1, max_delay=2.0)
DEFAULT_MAX_BUFFERED_BATCHES = 10

type RecordInput = CrawlRecord | Mapping[str, Any]


def describe(error: BaseException) -> str:
    # str(), not repr(): UnicodeEncodeError's repr embeds the whole text it failed on,
    # which for a batch means every record in it.
    return f"{type(error).__name__}: {error}"


class StorageOptions(TypedDict, total=False):
    batch_size: int
    max_buffered: int | None
    retry: RetryPolicy | None
    sleep: Sleep


class StorageError(Exception):
    pass


class StorageClosedError(StorageError):
    pass


class StorageFullError(StorageError):
    pass


class StorageWriteError(StorageError):
    pass


class DataStorage(ABC):
    def __init__(
        self,
        *,
        batch_size: int = 100,
        max_buffered: int | None = None,
        retry: RetryPolicy | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {batch_size}")
        if max_buffered is None:
            max_buffered = batch_size * DEFAULT_MAX_BUFFERED_BATCHES
        if max_buffered < batch_size:
            raise ValueError(f"max_buffered must be >= batch_size, got {max_buffered}")
        self._batch_size = batch_size
        self._max_buffered = max_buffered
        self._retry = retry if retry is not None else DEFAULT_RETRY
        self._sleep = sleep
        self._flush_threshold = batch_size
        self._buffer: list[CrawlRecord] = []
        self._lock = asyncio.Lock()
        self._closed = False
        self._released = False
        self._stats = SaveStats()

    @property
    def buffered(self) -> int:
        return len(self._buffer)

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def stats(self) -> SaveStats:
        return self._stats

    async def save(self, record: RecordInput) -> None:
        if self._closed:
            raise StorageClosedError("storage is closed")
        # Validate before buffering: a bad record must fail here, for its caller,
        # not later in a flush where it would take other records down with it.
        accepted = to_record(record)
        if len(self._buffer) >= self._max_buffered:
            await self._make_room(accepted)
        self._buffer.append(accepted)
        if len(self._buffer) >= self._flush_threshold:
            await self._flush(only_if_full=True)

    async def flush(self) -> None:
        await self._flush(only_if_full=False)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Hold the lock until resources are released: a flush queued behind us would
        # otherwise retry a failed batch against an already closed file or connection.
        async with self._lock:
            try:
                await self._drain(only_if_full=False)
            finally:
                if self._buffer:
                    self._stats.dropped += len(self._buffer)
                    logger.error("Storage closed with %d unsaved records", len(self._buffer))
                    self._buffer.clear()
                self._released = True
                await self._close()

    def _is_retryable(self, error: Exception) -> bool:
        return False

    def _describe(self, record: CrawlRecord) -> str:
        return record.url

    async def _make_room(self, record: CrawlRecord) -> None:
        # A full buffer means the backend kept failing: give it one more chance
        # before rejecting, otherwise a recovered backend would never be drained.
        cause: StorageWriteError | None = None
        try:
            await self._flush(only_if_full=True)
        except StorageWriteError as e:
            cause = e
        if len(self._buffer) >= self._max_buffered:
            self._stats.rejected += 1
            logger.warning("Storage buffer is full, rejected %s", self._describe(record))
            raise StorageFullError(
                f"{self._max_buffered} records buffered, rejected {self._describe(record)}"
            ) from cause

    async def _flush(self, *, only_if_full: bool) -> None:
        async with self._lock:
            await self._drain(only_if_full=only_if_full)

    async def _drain(self, *, only_if_full: bool) -> None:
        if self._released:
            raise StorageClosedError("storage is closed")
        # Savers that queued on the lock while a batch was being written must
        # re-check: an earlier waiter may have already drained the buffer.
        if not self._buffer or (only_if_full and len(self._buffer) < self._flush_threshold):
            return
        batch, self._buffer = self._buffer, []
        try:
            await self._write_with_retry(batch)
        except Exception as e:
            if self._is_retryable(e):
                self._keep_for_later(batch, e)
            else:
                await self._salvage(batch, e)
        except BaseException:
            self._buffer[:0] = batch
            raise
        else:
            self._flush_threshold = self._batch_size

    async def _write_with_retry(self, batch: Sequence[CrawlRecord]) -> None:
        attempt = 0
        while True:
            try:
                await self._write_batch(batch)
            except Exception as e:
                self._stats.errors_by_type[type(e).__name__] += 1
                if not self._is_retryable(e) or not self._retry.should_retry(attempt):
                    raise
                delay = self._retry.delay(attempt)
                attempt += 1
                self._stats.retries += 1
                logger.warning(
                    "Writing %d records failed (%s), retry %d/%d in %.2fs",
                    len(batch),
                    describe(e),
                    attempt,
                    self._retry.max_retries,
                    delay,
                )
                await self._sleep(delay)
            else:
                self._stats.saved += len(batch)
                self._stats.batches += 1
                return

    def _keep_for_later(self, batch: Sequence[CrawlRecord], error: Exception) -> None:
        # The backend may recover: keep the data and try again only after another
        # batch has accumulated, instead of hammering it on every save.
        self._buffer[:0] = batch
        self._flush_threshold = min(len(self._buffer) + self._batch_size, self._max_buffered)
        logger.error(
            "Gave up writing %d records (%s), keeping them buffered (%d in buffer)",
            len(batch),
            describe(error),
            len(self._buffer),
        )
        raise StorageWriteError(
            f"failed to write {len(batch)} records: {describe(error)}"
        ) from error

    async def _salvage(self, batch: Sequence[CrawlRecord], error: Exception) -> None:
        # A permanent error may come from a single bad record (e.g. unencodable text):
        # write the rest one by one so it does not take the whole batch down with it.
        lost: list[tuple[CrawlRecord, Exception]] = []
        if len(batch) == 1:
            lost.append((batch[0], error))
        else:
            logger.warning(
                "Batch of %d failed (%s), writing records one by one", len(batch), describe(error)
            )
            for record in batch:
                try:
                    await self._write_batch([record])
                except Exception as e:
                    self._stats.errors_by_type[type(e).__name__] += 1
                    lost.append((record, e))
                else:
                    self._stats.saved += 1
        self._flush_threshold = self._batch_size
        self._stats.dropped += len(lost)
        for record, reason in lost:
            logger.error("Dropped record %s: %s", self._describe(record), describe(reason))
        if lost:
            raise StorageWriteError(
                f"dropped {len(lost)} of {len(batch)} records: {describe(lost[0][1])}"
            ) from error

    @abstractmethod
    async def _write_batch(self, records: Sequence[CrawlRecord]) -> None: ...

    async def _close(self) -> None:
        return None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()
