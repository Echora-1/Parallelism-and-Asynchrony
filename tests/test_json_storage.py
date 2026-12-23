import errno
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from crawler.storage.base import StorageWriteError
from crawler.storage.json_storage import JSONStorage
from crawler.storage.record import CrawlRecord, record_from_dict

START = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def record(n: int, **overrides: Any) -> CrawlRecord:
    values: dict[str, Any] = {
        "url": f"https://example.com/{n}",
        "title": f"Страница {n}",
        "text": f'Line one, "quoted" {n}\nline two\ttab',
        "links": (f"https://example.com/{n + 1}",),
        "metadata": {"title": None, "description": "desc", "keywords": ["a"]},
        "crawled_at": START + timedelta(seconds=n),
        "status_code": 200,
        "content_type": "text/html",
    }
    values.update(overrides)
    return CrawlRecord(**values)


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def read_lines(path: Path) -> list[CrawlRecord]:
    return [record_from_dict(json.loads(line)) for line in read_text(path).splitlines()]


async def test_lines_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "out.jsonl"
    records = [record(n) for n in range(5)]

    async with JSONStorage(path, batch_size=2) as storage:
        for r in records:
            await storage.save(r)

    assert read_lines(path) == records
    assert storage.written == 5


async def test_lines_keep_one_record_per_line_and_raw_unicode(tmp_path: Path) -> None:
    path = tmp_path / "out.jsonl"

    async with JSONStorage(path) as storage:
        await storage.save(record(1, text="multi\nline\r\ntext 🚀"))

    lines = read_text(path).splitlines()
    assert len(lines) == 1
    assert "Страница 1" in lines[0]
    assert "🚀" in lines[0]


async def test_lines_are_on_disk_after_each_batch(tmp_path: Path) -> None:
    path = tmp_path / "out.jsonl"
    storage = JSONStorage(path, batch_size=2)

    await storage.save(record(1))
    await storage.save(record(2))
    await storage.save(record(3))

    assert read_lines(path) == [record(1), record(2)]
    await storage.close()
    assert read_lines(path) == [record(1), record(2), record(3)]


async def test_empty_storage_leaves_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "out.jsonl"

    async with JSONStorage(path):
        pass

    assert read_text(path) == ""


async def test_creates_parent_directories(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "dir" / "out.jsonl"

    async with JSONStorage(path) as storage:
        await storage.save(record(1))

    assert read_lines(path) == [record(1)]


async def test_overwrites_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "out.jsonl"
    path.write_text("stale\n", encoding="utf-8")

    async with JSONStorage(path) as storage:
        await storage.save(record(1))

    assert read_lines(path) == [record(1)]


async def test_large_volume_keeps_every_record_in_order(tmp_path: Path) -> None:
    path = tmp_path / "out.jsonl"
    records = [record(n, text="x" * 10_000) for n in range(1_000)]

    async with JSONStorage(path, batch_size=100) as storage:
        for r in records:
            await storage.save(r)

    assert read_lines(path) == records


async def test_permanent_os_error_is_not_retried(tmp_path: Path) -> None:
    sleeps: list[float] = []

    async def no_sleep(delay: float) -> None:
        sleeps.append(delay)

    storage = JSONStorage(tmp_path, batch_size=1, sleep=no_sleep)  # a directory is not a file

    with pytest.raises(StorageWriteError) as excinfo:
        await storage.save(record(1))

    assert isinstance(excinfo.value.__cause__, IsADirectoryError)
    assert sleeps == []
    assert storage.stats.dropped == 1
    assert storage.written == 0


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (OSError(errno.ENOSPC, "No space left on device"), True),
        (OSError(errno.EIO, "I/O error"), True),
        (PermissionError(errno.EACCES, "Permission denied"), False),
        (IsADirectoryError(errno.EISDIR, "Is a directory"), False),
        (UnicodeEncodeError("cp1251", "🚀", 0, 1, "unencodable"), False),
    ],
    ids=["disk-full", "io-error", "permission", "is-directory", "unicode"],
)
def test_file_errors_classification(tmp_path: Path, error: Exception, retryable: bool) -> None:
    assert JSONStorage(tmp_path / "out.jsonl")._is_retryable(error) is retryable
