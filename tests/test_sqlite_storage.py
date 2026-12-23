import asyncio
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from crawler.retry import RetryPolicy
from crawler.storage.base import StorageClosedError, StorageWriteError
from crawler.storage.record import CrawlRecord, record_from_row
from crawler.storage.sqlite_storage import SQLiteStorage

START = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def record(n: int, **overrides: Any) -> CrawlRecord:
    values: dict[str, Any] = {
        "url": f"https://example.com/{n}",
        "title": f"Страница {n}",
        "text": f'Body {n}, "quoted"\nline 🚀 \'; DROP TABLE pages; --',
        "links": (f"https://example.com/{n + 1}", "https://example.com/shared"),
        "metadata": {"title": None, "description": "desc", "keywords": ["a", "б"]},
        "crawled_at": START + timedelta(seconds=n),
        "status_code": 200,
        "content_type": "text/html",
    }
    values.update(overrides)
    return CrawlRecord(**values)


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


def read_records(path: Path) -> list[CrawlRecord]:
    with connect(path) as conn:
        rows = conn.execute("SELECT * FROM pages ORDER BY id").fetchall()
    return [record_from_row(dict(row)) for row in rows]


def query(path: Path, sql: str, *params: Any) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(path)) as conn:
        return [tuple(row) for row in conn.execute(sql, params)]


async def test_round_trip_across_batches(tmp_path: Path) -> None:
    path = tmp_path / "crawl.db"
    records = [record(n) for n in range(7)]

    async with SQLiteStorage(path, batch_size=3) as storage:
        for r in records:
            await storage.save(r)

    assert read_records(path) == records
    assert storage.stats.saved == 7
    assert storage.stats.batches == 3


async def test_keeps_null_and_empty_title_apart(tmp_path: Path) -> None:
    path = tmp_path / "crawl.db"

    async with SQLiteStorage(path) as storage:
        await storage.save(record(1, title=None))
        await storage.save(record(2, title=""))

    assert [r.title for r in read_records(path)] == [None, ""]


async def test_init_db_creates_table_and_indexes_idempotently(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "crawl.db"

    async with SQLiteStorage(path) as storage:
        await storage.init_db()
        await storage.init_db()

    indexes = query(path, "SELECT name FROM sqlite_master WHERE type = 'index' ORDER BY name")
    assert ("idx_pages_crawled_at",) in indexes
    assert ("idx_pages_status_code",) in indexes
    assert query(path, "SELECT count(*) FROM pages") == [(0,)]


async def test_empty_storage_still_creates_schema(tmp_path: Path) -> None:
    path = tmp_path / "crawl.db"

    async with SQLiteStorage(path):
        pass

    assert query(path, "SELECT count(*) FROM pages") == [(0,)]


async def test_init_db_after_close_is_rejected(tmp_path: Path) -> None:
    storage = SQLiteStorage(tmp_path / "crawl.db")
    await storage.close()

    with pytest.raises(StorageClosedError):
        await storage.init_db()


async def test_init_db_concurrent_with_writes_opens_one_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "crawl.db"
    connects: list[Path] = []
    real_connect = aiosqlite.connect

    def counting_connect(database: Path, **kwargs: Any) -> aiosqlite.Connection:
        connects.append(database)
        return real_connect(database, **kwargs)

    monkeypatch.setattr(aiosqlite, "connect", counting_connect)
    storage = SQLiteStorage(path, batch_size=1)

    await asyncio.gather(storage.init_db(), storage.save(record(1)), storage.init_db())
    await storage.close()

    assert connects == [path]
    assert read_records(path) == [record(1)]


async def test_recrawled_url_updates_the_existing_row(tmp_path: Path) -> None:
    path = tmp_path / "crawl.db"

    async with SQLiteStorage(path) as storage:
        await storage.save(record(1))
        await storage.save(record(1, title="Updated", status_code=203))

    assert query(path, "SELECT count(*), title, status_code FROM pages") == [(1, "Updated", 203)]


async def test_upsert_works_across_runs(tmp_path: Path) -> None:
    path = tmp_path / "crawl.db"
    async with SQLiteStorage(path) as storage:
        await storage.save(record(1))
        await storage.save(record(2))

    async with SQLiteStorage(path) as storage:
        await storage.save(record(2, title="Second run"))
        await storage.save(record(3))

    assert query(path, "SELECT url, title FROM pages ORDER BY id") == [
        ("https://example.com/1", "Страница 1"),
        ("https://example.com/2", "Second run"),
        ("https://example.com/3", "Страница 3"),
    ]


async def test_indexes_are_used_by_typical_queries(tmp_path: Path) -> None:
    path = tmp_path / "crawl.db"
    async with SQLiteStorage(path):
        pass

    by_status = query(path, "EXPLAIN QUERY PLAN SELECT url FROM pages WHERE status_code = 404")
    latest = query(path, "EXPLAIN QUERY PLAN SELECT url FROM pages ORDER BY crawled_at DESC")

    assert "idx_pages_status_code" in str(by_status)
    assert "idx_pages_crawled_at" in str(latest)


async def test_links_are_searchable_with_json_functions(tmp_path: Path) -> None:
    path = tmp_path / "crawl.db"
    async with SQLiteStorage(path) as storage:
        await storage.save(record(1))
        await storage.save(record(2))

    linking_to_2 = query(
        path,
        "SELECT url FROM pages, json_each(pages.links) WHERE json_each.value = ?",
        "https://example.com/2",
    )

    assert linking_to_2 == [("https://example.com/1",)]


async def test_failed_batch_is_rolled_back_and_good_records_salvaged(tmp_path: Path) -> None:
    path = tmp_path / "crawl.db"
    async with SQLiteStorage(path):
        pass
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TRIGGER reject_bad BEFORE INSERT ON pages "
            "WHEN NEW.url = 'https://example.com/2' "
            "BEGIN SELECT RAISE(ABORT, 'bad record'); END"
        )
        conn.commit()

    storage = SQLiteStorage(path, batch_size=3)
    await storage.save(record(1))
    await storage.save(record(2))
    with pytest.raises(StorageWriteError, match="dropped 1 of 3") as excinfo:
        await storage.save(record(3))
    await storage.close()

    assert isinstance(excinfo.value.__cause__, sqlite3.IntegrityError)
    assert query(path, "SELECT url FROM pages ORDER BY id") == [
        ("https://example.com/1",),
        ("https://example.com/3",),
    ]
    assert storage.stats.dropped == 1


async def test_locked_database_is_retried_until_released(tmp_path: Path) -> None:
    path = tmp_path / "crawl.db"
    async with SQLiteStorage(path):
        pass

    blocker = sqlite3.connect(path, isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    sleeps: list[float] = []

    async def release_lock_on_first_backoff(delay: float) -> None:
        sleeps.append(delay)
        if blocker.in_transaction:
            blocker.execute("COMMIT")

    storage = SQLiteStorage(
        path,
        batch_size=1,
        timeout=0,
        retry=RetryPolicy(max_retries=3, base_delay=0.1),
        sleep=release_lock_on_first_backoff,
    )
    try:
        await storage.save(record(1))
        await storage.close()
    finally:
        blocker.close()

    assert sleeps == [0.1]
    assert storage.stats.retries == 1
    assert storage.stats.errors_by_type == {"OperationalError": 1}
    assert read_records(path) == [record(1)]


def sqlite_error(code: int) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("simulated")
    error.sqlite_errorcode = code
    return error


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (sqlite_error(sqlite3.SQLITE_BUSY), True),
        (sqlite_error(sqlite3.SQLITE_LOCKED), True),
        (sqlite_error(sqlite3.SQLITE_FULL), True),
        (sqlite_error(sqlite3.SQLITE_IOERR), True),
        (sqlite_error(sqlite3.SQLITE_BUSY_SNAPSHOT), True),
        (sqlite_error(sqlite3.SQLITE_CANTOPEN), False),
        (sqlite_error(sqlite3.SQLITE_READONLY), False),
        (sqlite3.IntegrityError("UNIQUE constraint failed"), False),
        (PermissionError("denied"), False),
        (OSError("disk hiccup"), True),
    ],
    ids=[
        "busy",
        "locked",
        "full",
        "ioerr",
        "busy-snapshot",
        "cantopen",
        "readonly",
        "integrity",
        "permission",
        "os-error",
    ],
)
def test_error_classification(tmp_path: Path, error: Exception, retryable: bool) -> None:
    assert SQLiteStorage(tmp_path / "crawl.db")._is_retryable(error) is retryable
