import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from crawler.storage.base import DataStorage
from crawler.storage.csv_storage import CSVStorage
from crawler.storage.json_storage import JSONStorage
from crawler.storage.readers import read_csv, read_json, read_records, read_sqlite
from crawler.storage.record import RECORD_FIELDS, CrawlRecord
from crawler.storage.sqlite_storage import SQLiteStorage

START = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def record(n: int, **overrides: Any) -> CrawlRecord:
    values: dict[str, Any] = {
        "url": f"https://example.com/{n}",
        "title": f"Страница {n}",
        "text": f'Body {n}, "quoted"\nline 🚀',
        "links": (f"https://example.com/{n + 1}",),
        "metadata": {"title": None, "description": "desc", "keywords": ["a"]},
        "crawled_at": START + timedelta(seconds=n),
        "status_code": 200,
        "content_type": "text/html",
    }
    values.update(overrides)
    return CrawlRecord(**values)


async def collect(records: AsyncIterator[CrawlRecord]) -> list[CrawlRecord]:
    return [r async for r in records]


async def write(storage: DataStorage, records: list[CrawlRecord]) -> None:
    async with storage:
        for r in records:
            await storage.save(r)


RECORDS = [record(n) for n in range(5)]


@pytest.mark.parametrize("name", ["out.jsonl", "out.csv", "out.db"])
async def test_round_trip_through_every_storage(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    storages = {".jsonl": JSONStorage, ".csv": CSVStorage, ".db": SQLiteStorage}
    await write(storages[path.suffix](path, batch_size=2), RECORDS)

    assert await collect(read_records(path)) == RECORDS


@pytest.mark.parametrize("name", ["out.jsonl", "out.csv", "out.db"])
async def test_dicts_saved_to_every_storage_read_back_as_records(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    storages = {".jsonl": JSONStorage, ".csv": CSVStorage, ".db": SQLiteStorage}
    async with storages[path.suffix](path, batch_size=2) as storage:
        for r in RECORDS:
            await storage.save({field: getattr(r, field) for field in RECORD_FIELDS})

    assert await collect(read_records(path)) == RECORDS


def test_unknown_format_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown storage format"):
        read_records(tmp_path / "out.xml")


async def test_json_reader_skips_truncated_and_invalid_lines(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "out.jsonl"
    await write(JSONStorage(path), RECORDS[:2])
    with path.open("a", encoding="utf-8") as f:
        f.write("\n")  # blank line is ignored silently
        f.write(json.dumps({"url": "https://example.com/x"}) + "\n")  # missing fields
        f.write('{"url": "https://example.com/cut", "ti')  # writer was killed mid-line

    assert await collect(read_json(path)) == RECORDS[:2]
    assert "out.jsonl:4" in caplog.text
    assert "out.jsonl:5" in caplog.text


async def test_csv_reader_handles_bom_and_custom_delimiter(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    await write(CSVStorage(path, encoding="utf-8-sig", delimiter=";"), RECORDS)

    assert await collect(read_csv(path, delimiter=";")) == RECORDS


async def test_csv_reader_reads_fields_over_default_limit(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    big = record(1, text="x" * 200_000)
    await write(CSVStorage(path), [big])

    assert await collect(read_csv(path)) == [big]


async def test_csv_reader_restores_missing_title(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    await write(CSVStorage(path), [record(1, title=None)])

    assert [r.title for r in await collect(read_csv(path))] == [None]


async def test_csv_reader_skips_corrupted_rows(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "out.csv"
    await write(CSVStorage(path), RECORDS[:2])
    with path.open("a", encoding="utf-8", newline="") as f:
        f.write(
            "https://example.com/bad,t,x,not-json,{},2026-12-23T10:00:00+00:00,200,text/html\r\n"
        )

    assert await collect(read_csv(path)) == RECORDS[:2]
    assert "Skipping" in caplog.text


async def test_sqlite_reader_returns_rows_in_insertion_order(tmp_path: Path) -> None:
    path = tmp_path / "out.db"
    await write(SQLiteStorage(path), list(reversed(RECORDS)))

    assert await collect(read_sqlite(path)) == list(reversed(RECORDS))


async def test_sqlite_reader_does_not_create_missing_database(tmp_path: Path) -> None:
    path = tmp_path / "typo.db"

    with pytest.raises(sqlite3.OperationalError):
        await collect(read_sqlite(path))

    assert not path.exists()


async def test_sqlite_reader_skips_corrupted_rows(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "out.db"
    await write(SQLiteStorage(path), RECORDS[:2])
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("UPDATE pages SET crawled_at = 'yesterday' WHERE url = ?", (RECORDS[1].url,))
        conn.commit()

    assert await collect(read_sqlite(path)) == RECORDS[:1]
    assert RECORDS[1].url in caplog.text
