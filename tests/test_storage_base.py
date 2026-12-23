import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from crawler.storage.base import DataStorage, StorageClosedError
from crawler.storage.record import CrawlRecord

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
    def __init__(self, *, batch_size: int = 3) -> None:
        super().__init__(batch_size=batch_size)
        self.batches: list[list[str]] = []
        self.fail_next = 0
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
        self.batches.append(urls(records))

    async def _close(self) -> None:
        self.resources_closed += 1


def test_rejects_non_positive_batch_size() -> None:
    with pytest.raises(ValueError, match="batch_size"):
        FakeStorage(batch_size=0)


async def test_buffers_until_batch_is_full() -> None:
    storage = FakeStorage(batch_size=3)

    await storage.save(record(1))
    await storage.save(record(2))
    assert storage.batches == []
    assert storage.pending == 2

    await storage.save(record(3))
    assert storage.batches == [urls([record(1), record(2), record(3)])]
    assert storage.pending == 0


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
    assert storage.pending == 0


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


async def test_failed_write_keeps_batch_for_next_flush() -> None:
    storage = FakeStorage(batch_size=2)
    storage.fail_next = 1
    await storage.save(record(1))

    with pytest.raises(OSError, match="disk full"):
        await storage.save(record(2))
    assert storage.pending == 2

    await storage.save(record(3))
    assert storage.batches == [[record(1).url, record(2).url, record(3).url]]


async def test_close_releases_resources_even_if_final_flush_fails() -> None:
    storage = FakeStorage(batch_size=10)
    storage.fail_next = 1
    await storage.save(record(1))

    with pytest.raises(OSError):
        await storage.close()

    assert storage.resources_closed == 1
    assert storage.closed


async def test_cancelled_write_keeps_batch() -> None:
    storage = FakeStorage(batch_size=1)
    storage.permits = asyncio.Semaphore(0)

    task = asyncio.create_task(storage.save(record(1)))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert storage.pending == 1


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
    assert storage.pending == 1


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
        with pytest.raises(OSError, match="disk full"):
            await closing
        with pytest.raises(StorageClosedError):
            await flushing

    assert storage.writes_after_close == 0
    assert storage.resources_closed == 1
    assert storage.pending == 1
