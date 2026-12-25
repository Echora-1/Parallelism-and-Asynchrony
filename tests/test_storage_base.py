import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from crawler.retry import RetryPolicy
from crawler.storage.base import (
    DataStorage,
    StorageClosedError,
    StorageFullError,
    StorageWriteError,
)
from crawler.storage.record import CrawlRecord, InvalidRecordError

MOMENT = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def record(n: int) -> CrawlRecord:
    return CrawlRecord(
        url=f"https://example.com/{n}",
        title=None,
        text="",
        links=(),
        metadata={},
        crawled_at=MOMENT,
        status_code=200,
        content_type="text/html",
    )


def urls(batch: Sequence[CrawlRecord]) -> list[str]:
    return [r.url for r in batch]


class FakeStorage(DataStorage):
    def __init__(
        self,
        *,
        batch_size: int = 3,
        max_buffered: int | None = None,
        max_retries: int = 0,
        retryable: bool = True,
    ) -> None:
        self.sleeps: list[float] = []
        super().__init__(
            batch_size=batch_size,
            max_buffered=max_buffered,
            retry=RetryPolicy(max_retries=max_retries, base_delay=0.1),
            sleep=self._sleep_instantly,
        )
        self.retryable = retryable
        self.batches: list[list[str]] = []
        self.received: list[CrawlRecord] = []
        self.fail_next = 0
        self.poison: set[str] = set()
        self.permits: asyncio.Semaphore | None = None
        self.resources_closed = 0
        self.writes_after_close = 0

    async def _write_batch(self, records: Sequence[CrawlRecord]) -> None:
        if self.permits is not None:
            await self.permits.acquire()
        if self.resources_closed:
            self.writes_after_close += 1
        if self.fail_next:
            self.fail_next -= 1
            raise OSError("disk full")
        if any(r.url in self.poison for r in records):
            raise ValueError("cannot encode record")
        self.batches.append(urls(records))
        self.received.extend(records)

    async def _close(self) -> None:
        self.resources_closed += 1

    def _is_retryable(self, error: Exception) -> bool:
        return self.retryable and isinstance(error, OSError)

    async def _sleep_instantly(self, delay: float) -> None:
        self.sleeps.append(delay)


def test_rejects_non_positive_batch_size() -> None:
    with pytest.raises(ValueError, match="batch_size"):
        FakeStorage(batch_size=0)


def test_rejects_max_buffered_below_batch_size() -> None:
    with pytest.raises(ValueError, match="max_buffered"):
        FakeStorage(batch_size=10, max_buffered=5)


async def test_buffers_until_batch_is_full() -> None:
    storage = FakeStorage(batch_size=3)

    await storage.save(record(1))
    await storage.save(record(2))
    assert storage.batches == []
    assert storage.buffered == 2

    await storage.save(record(3))
    assert storage.batches == [urls([record(1), record(2), record(3)])]
    assert storage.buffered == 0


async def test_batch_size_one_writes_every_record() -> None:
    storage = FakeStorage(batch_size=1)

    await storage.save(record(1))
    await storage.save(record(2))

    assert storage.batches == [[record(1).url], [record(2).url]]


async def test_flush_writes_partial_batch() -> None:
    storage = FakeStorage(batch_size=10)
    await storage.save(record(1))

    await storage.flush()

    assert storage.batches == [[record(1).url]]
    assert storage.buffered == 0


async def test_flush_on_empty_buffer_writes_nothing() -> None:
    storage = FakeStorage()

    await storage.flush()

    assert storage.batches == []


async def test_close_flushes_and_releases_resources_once() -> None:
    storage = FakeStorage(batch_size=10)
    await storage.save(record(1))

    await storage.close()
    await storage.close()

    assert storage.batches == [[record(1).url]]
    assert storage.resources_closed == 1
    assert storage.closed


async def test_save_after_close_is_rejected() -> None:
    storage = FakeStorage()
    await storage.close()

    with pytest.raises(StorageClosedError):
        await storage.save(record(1))


async def test_flush_after_close_is_rejected() -> None:
    storage = FakeStorage()
    await storage.close()

    with pytest.raises(StorageClosedError):
        await storage.flush()


async def test_context_manager_closes_storage() -> None:
    async with FakeStorage(batch_size=10) as storage:
        await storage.save(record(1))

    assert storage.batches == [[record(1).url]]
    assert storage.resources_closed == 1


async def test_retryable_failure_keeps_batch_until_another_batch_accumulates() -> None:
    storage = FakeStorage(batch_size=2)
    storage.fail_next = 1
    await storage.save(record(1))

    with pytest.raises(StorageWriteError, match="disk full"):
        await storage.save(record(2))
    assert storage.buffered == 2

    await storage.save(record(3))  # no new attempt yet: the backend just failed
    assert storage.batches == []

    await storage.save(record(4))
    assert storage.batches == [urls([record(1), record(2), record(3), record(4)])]
    assert storage.buffered == 0


async def test_close_drops_unsaved_records_and_still_releases_resources() -> None:
    storage = FakeStorage(batch_size=10)
    storage.fail_next = 1
    await storage.save(record(1))

    with pytest.raises(StorageWriteError):
        await storage.close()

    assert storage.resources_closed == 1
    assert storage.closed
    assert storage.buffered == 0
    assert storage.stats.dropped == 1


async def test_retries_with_backoff_until_success() -> None:
    storage = FakeStorage(batch_size=1, max_retries=3)
    storage.fail_next = 2

    await storage.save(record(1))

    assert storage.batches == [[record(1).url]]
    assert storage.sleeps == [0.1, 0.2]
    assert storage.stats.retries == 2
    assert storage.stats.errors_by_type == {"OSError": 2}
    assert storage.stats.saved == 1
    assert storage.stats.batches == 1


async def test_gives_up_after_max_retries() -> None:
    storage = FakeStorage(batch_size=1, max_retries=2)
    storage.fail_next = 10

    with pytest.raises(StorageWriteError):
        await storage.save(record(1))

    assert len(storage.sleeps) == 2
    assert storage.stats.failed_attempts == 3
    assert storage.stats.saved == 0
    assert storage.buffered == 1


async def test_permanent_error_is_not_retried_and_drops_the_record() -> None:
    storage = FakeStorage(batch_size=1, max_retries=3)
    storage.poison = {record(1).url}

    with pytest.raises(StorageWriteError, match="dropped 1 of 1"):
        await storage.save(record(1))

    assert storage.sleeps == []
    assert storage.buffered == 0
    assert storage.stats.dropped == 1


async def test_bad_record_does_not_take_down_the_whole_batch() -> None:
    storage = FakeStorage(batch_size=3)
    storage.poison = {record(2).url}
    await storage.save(record(1))
    await storage.save(record(2))

    with pytest.raises(StorageWriteError, match="dropped 1 of 3"):
        await storage.save(record(3))

    assert storage.batches == [[record(1).url], [record(3).url]]
    assert storage.stats.saved == 2
    assert storage.stats.dropped == 1
    assert storage.buffered == 0


async def test_full_buffer_rejects_records_until_backend_recovers() -> None:
    storage = FakeStorage(batch_size=2, max_buffered=4)
    storage.fail_next = 1_000
    await storage.save(record(1))
    with pytest.raises(StorageWriteError):
        await storage.save(record(2))
    await storage.save(record(3))
    with pytest.raises(StorageWriteError):
        await storage.save(record(4))

    with pytest.raises(StorageFullError, match="rejected https://example.com/5"):
        await storage.save(record(5))
    assert storage.buffered == 4
    assert storage.stats.rejected == 1

    storage.fail_next = 0
    await storage.save(record(6))

    assert storage.batches == [urls([record(n) for n in range(1, 5)])]
    assert storage.buffered == 1
    assert storage.stats.lost == 1


async def test_cancelled_write_keeps_batch() -> None:
    storage = FakeStorage(batch_size=1)
    storage.permits = asyncio.Semaphore(0)

    task = asyncio.create_task(storage.save(record(1)))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert storage.buffered == 1


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


async def test_concurrent_saves_write_each_record_once_in_full_batches() -> None:
    storage = FakeStorage(batch_size=3)
    storage.permits = asyncio.Semaphore(0)

    tasks = [asyncio.create_task(storage.save(record(n))) for n in range(3)]
    await settle()  # batch 0-2 is blocked inside _write_batch
    tasks += [asyncio.create_task(storage.save(record(n))) for n in range(3, 7)]
    await settle()  # saves of 5 and 6 found a full buffer and queued on the lock

    storage.permits.release()
    await settle()  # batch 0-2 done; the saver of 5 took 3-6 and is blocked writing it
    tasks.append(asyncio.create_task(storage.save(record(7))))
    await settle()

    storage.permits.release()
    async with asyncio.timeout(1):  # an extra flush of record 7 would block here forever
        await asyncio.gather(*tasks)

    # the saver of 6 woke up to a buffer holding only record 7: it must not flush it
    assert storage.batches == [
        urls([record(n) for n in range(3)]),
        urls([record(n) for n in range(3, 7)]),
    ]
    assert storage.buffered == 1


async def test_flush_queued_behind_failing_close_does_not_touch_released_resources() -> None:
    storage = FakeStorage(batch_size=10)
    storage.permits = asyncio.Semaphore(0)
    storage.fail_next = 1
    await storage.save(record(1))

    closing = asyncio.create_task(storage.close())
    await settle()  # the final flush is blocked inside _write_batch
    flushing = asyncio.create_task(storage.flush())
    await settle()  # the explicit flush is queued on the lock
    storage.permits.release()
    storage.permits.release()

    async with asyncio.timeout(1):
        with pytest.raises(StorageWriteError, match="disk full"):
            await closing
        with pytest.raises(StorageClosedError):
            await flushing

    assert storage.writes_after_close == 0
    assert storage.resources_closed == 1
    assert storage.stats.dropped == 1


def as_dict(n: int) -> dict[str, Any]:
    return {
        "url": f"https://example.com/{n}",
        "text": "",
        "status_code": 200,
        "content_type": "text/html",
        "crawled_at": MOMENT,
    }


async def test_save_accepts_a_dict_and_writes_it_as_a_record() -> None:
    storage = FakeStorage(batch_size=1)

    await storage.save(as_dict(1))

    assert storage.received == [record(1)]
    assert storage.stats.saved == 1


async def test_dicts_and_records_mix_in_one_batch() -> None:
    storage = FakeStorage(batch_size=2)

    await storage.save(record(1))
    await storage.save(as_dict(2))

    assert storage.batches == [["https://example.com/1", "https://example.com/2"]]


async def test_invalid_dict_is_rejected_by_save_without_touching_the_buffer() -> None:
    storage = FakeStorage(batch_size=2)
    await storage.save(record(1))
    bad = as_dict(2)
    del bad["url"]

    with pytest.raises(InvalidRecordError, match="missing fields: url"):
        await storage.save(bad)

    assert storage.buffered == 1
    assert storage.stats.dropped == 0
    assert storage.stats.rejected == 0
    await storage.save(record(3))
    assert storage.batches == [["https://example.com/1", "https://example.com/3"]]


async def test_save_rejects_unsupported_types() -> None:
    storage = FakeStorage()

    with pytest.raises(TypeError, match="got int"):
        await storage.save(42)  # type: ignore[arg-type]

    assert storage.buffered == 0
