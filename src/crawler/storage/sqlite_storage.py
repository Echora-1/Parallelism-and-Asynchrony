import contextlib
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Unpack

import aiofiles.os
import aiosqlite

from crawler.storage.base import DataStorage, StorageClosedError, StorageOptions
from crawler.storage.file_storage import PERMANENT_OS_ERRORS
from crawler.storage.record import RECORD_FIELDS, CrawlRecord, record_to_row

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    id           INTEGER PRIMARY KEY,
    url          TEXT    NOT NULL UNIQUE,
    title        TEXT,
    text         TEXT    NOT NULL,
    links        TEXT    NOT NULL CHECK (json_valid(links)),
    metadata     TEXT    NOT NULL CHECK (json_valid(metadata)),
    crawled_at   TEXT    NOT NULL,
    status_code  INTEGER NOT NULL,
    content_type TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pages_crawled_at ON pages (crawled_at);
CREATE INDEX IF NOT EXISTS idx_pages_status_code ON pages (status_code);
"""

UPSERT = (
    f"INSERT INTO pages ({', '.join(RECORD_FIELDS)}) "
    f"VALUES ({', '.join(f':{name}' for name in RECORD_FIELDS)}) "
    "ON CONFLICT (url) DO UPDATE SET "
    + ", ".join(f"{name} = excluded.{name}" for name in RECORD_FIELDS if name != "url")
)

# Primary result codes (the low byte of extended codes such as SQLITE_BUSY_SNAPSHOT):
# another connection holds the lock, or the disk is full or misbehaving.
RETRYABLE_SQLITE_CODES = frozenset(
    {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR}
)


class SQLiteStorage(DataStorage):
    def __init__(
        self,
        path: str | Path,
        *,
        timeout: float = 5.0,
        **options: Unpack[StorageOptions],
    ) -> None:
        super().__init__(**options)
        self._path = Path(path)
        self._timeout = timeout
        self._db: aiosqlite.Connection | None = None

    @property
    def path(self) -> Path:
        return self._path

    async def init_db(self) -> None:
        # _write_batch already runs under the lock and calls _ensure_db directly:
        # going through init_db there would try to take the same lock twice.
        async with self._lock:
            if self.closed:
                raise StorageClosedError("storage is closed")
            await self._ensure_db()

    def _is_retryable(self, error: Exception) -> bool:
        if isinstance(error, sqlite3.OperationalError):
            return error.sqlite_errorcode & 0xFF in RETRYABLE_SQLITE_CODES
        return isinstance(error, OSError) and not isinstance(error, PERMANENT_OS_ERRORS)

    async def _write_batch(self, records: Sequence[CrawlRecord]) -> None:
        db = await self._ensure_db()
        try:
            await db.executemany(UPSERT, [record_to_row(r) for r in records])
            await db.commit()
        except BaseException:
            # One transaction per batch: a failed batch leaves no rows behind,
            # so a retry cannot duplicate anything.
            with contextlib.suppress(sqlite3.Error):
                await db.rollback()
            raise

    async def _close(self) -> None:
        db = await self._ensure_db()
        self._db = None
        await db.close()

    async def _ensure_db(self) -> aiosqlite.Connection:
        if self._db is None:
            await aiofiles.os.makedirs(self._path.parent, exist_ok=True)
            db = await aiosqlite.connect(self._path, timeout=self._timeout)
            try:
                # WAL lets readers (e.g. a stats query) run while the crawler is writing.
                await db.execute("PRAGMA journal_mode=WAL")
                await db.executescript(SCHEMA)
            except BaseException:
                await db.close()
                raise
            self._db = db
        return self._db
