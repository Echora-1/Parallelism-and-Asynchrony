import csv
import io
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path

import aiofiles
import aiosqlite

from crawler.storage.csv_storage import record_from_csv_row
from crawler.storage.record import RECORD_FIELDS, CrawlRecord, record_from_dict, record_from_row

logger = logging.getLogger(__name__)

# The csv module refuses fields over 128 KiB by default, and page text can be longer.
# The limit is process-wide; 2**31 - 1 is the largest value every platform accepts.
CSV_FIELD_SIZE_LIMIT = 2**31 - 1


async def read_json(path: str | Path) -> AsyncIterator[CrawlRecord]:
    async with aiofiles.open(path, encoding="utf-8") as f:
        line_no = 0
        async for line in f:
            line_no += 1
            if not line.strip():
                continue
            try:
                yield record_from_dict(json.loads(line))
            except ValueError as e:
                # A killed writer can leave a truncated last line: skip it, keep the rest.
                logger.warning("Skipping %s:%d: %s", path, line_no, e)


async def read_csv(
    path: str | Path, *, encoding: str = "utf-8-sig", delimiter: str = ","
) -> AsyncIterator[CrawlRecord]:
    # utf-8-sig also reads plain UTF-8; with "utf-8" a BOM would stick to the "url" header.
    async with aiofiles.open(path, encoding=encoding, newline="") as f:
        text = await f.read()
    if csv.field_size_limit() < CSV_FIELD_SIZE_LIMIT:
        csv.field_size_limit(CSV_FIELD_SIZE_LIMIT)
    reader = csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter)
    for row in reader:
        try:
            yield record_from_csv_row(row)
        except ValueError as e:
            logger.warning("Skipping %s row %d: %s", path, reader.line_num, e)


async def read_sqlite(path: str | Path) -> AsyncIterator[CrawlRecord]:
    async with aiosqlite.connect(_read_only_uri(path), uri=True) as db:
        db.row_factory = aiosqlite.Row
        sql = f"SELECT {', '.join(RECORD_FIELDS)} FROM pages ORDER BY id"
        async with db.execute(sql) as cursor:
            async for row in cursor:
                try:
                    yield record_from_row(dict(row))
                except ValueError as e:
                    logger.warning("Skipping %s row %s: %s", path, row["url"], e)


def _read_only_uri(path: str | Path) -> str:
    # Read-only mode: a typo in the path raises instead of creating an empty database.
    return f"{Path(path).absolute().as_uri()}?mode=ro"


def read_records(path: str | Path) -> AsyncIterator[CrawlRecord]:
    suffix = Path(path).suffix.lower()
    if suffix in {".jsonl", ".json"}:
        return read_json(path)
    if suffix == ".csv":
        return read_csv(path)
    if suffix in {".db", ".sqlite", ".sqlite3"}:
        return read_sqlite(path)
    raise ValueError(f"unknown storage format: {path}")
