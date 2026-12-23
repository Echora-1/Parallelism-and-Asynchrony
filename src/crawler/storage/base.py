import asyncio
from abc import ABC, abstractmethod
from collections.abc import Sequence
from types import TracebackType
from typing import Self

from crawler.storage.record import CrawlRecord


class StorageError(Exception):
    pass


class StorageClosedError(StorageError):
    pass


class DataStorage(ABC):
    def __init__(self, *, batch_size: int = 100) -> None:
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {batch_size}")
        self._batch_size = batch_size
        self._buffer: list[CrawlRecord] = []
        self._lock = asyncio.Lock()
        self._closed = False
        self._released = False

    @property
    def pending(self) -> int:
        return len(self._buffer)

    @property
    def closed(self) -> bool:
        return self._closed

    async def save(self, record: CrawlRecord) -> None:
        if self._closed:
            raise StorageClosedError("storage is closed")
        self._buffer.append(record)
        if len(self._buffer) >= self._batch_size:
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
                self._released = True
                await self._close()

    async def _flush(self, *, only_if_full: bool) -> None:
        async with self._lock:
            await self._drain(only_if_full=only_if_full)

    async def _drain(self, *, only_if_full: bool) -> None:
        if self._released:
            raise StorageClosedError("storage is closed")
        # Savers that queued on the lock while a batch was being written must
        # re-check: an earlier waiter may have already drained the buffer.
        if not self._buffer or (only_if_full and len(self._buffer) < self._batch_size):
            return
        batch, self._buffer = self._buffer, []
        try:
            await self._write_batch(batch)
        except BaseException:
            self._buffer[:0] = batch
            raise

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
