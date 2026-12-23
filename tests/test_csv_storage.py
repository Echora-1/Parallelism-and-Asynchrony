import csv
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from crawler.storage.base import StorageWriteError
from crawler.storage.csv_storage import CSVStorage, decode_row, encode_row
from crawler.storage.record import (
    RECORD_FIELDS,
    CrawlRecord,
    InvalidRecordError,
    record_from_dict,
)

START = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def record(n: int, **overrides: Any) -> CrawlRecord:
    values: dict[str, Any] = {
        "url": f"https://example.com/{n}",
        "title": f"Страница {n}",
        "text": f"Body {n}",
        "links": (f"https://example.com/{n + 1}",),
        "metadata": {"title": None, "description": "desc", "keywords": ["a", "б"]},
        "crawled_at": START + timedelta(seconds=n),
        "status_code": 200,
        "content_type": "text/html",
    }
    values.update(overrides)
    return CrawlRecord(**values)


def read_rows(path: Path, *, encoding: str = "utf-8", delimiter: str = ",") -> list[dict[str, str]]:
    with path.open(encoding=encoding, newline="") as f:
        return list(csv.DictReader(f, delimiter=delimiter))


def read_records(path: Path, **kwargs: Any) -> list[CrawlRecord]:
    return [record_from_dict(decode_row(row)) for row in read_rows(path, **kwargs)]


async def test_round_trip_across_batches(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    records = [record(n) for n in range(7)]

    async with CSVStorage(path, batch_size=3) as storage:
        for r in records:
            await storage.save(r)

    assert read_records(path) == records
    assert storage.written == 7


async def test_header_is_written_once_from_record_fields(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"

    async with CSVStorage(path, batch_size=1) as storage:
        await storage.save(record(1))
        await storage.save(record(2))

    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == ",".join(RECORD_FIELDS)
    assert sum(line == lines[0] for line in lines) == 1


async def test_empty_storage_leaves_header_only(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"

    async with CSVStorage(path):
        pass

    assert path.read_bytes() == (",".join(RECORD_FIELDS) + "\r\n").encode()


@pytest.mark.parametrize(
    "text",
    [
        "comma, inside",
        'double "quotes" inside',
        "multi\nline\r\ntext\rend",
        "semi;colon\ttab",
        "null \x00 byte",
        "emoji 🚀 и кириллица",
        "",
    ],
    ids=["comma", "quotes", "newlines", "semicolon-tab", "nul", "unicode", "empty"],
)
async def test_special_characters_survive(tmp_path: Path, text: str) -> None:
    path = tmp_path / "out.csv"
    original = record(1, text=text, title=text or None, links=(f"https://e.com/?q={text}",))

    async with CSVStorage(path) as storage:
        await storage.save(original)

    assert read_records(path) == [original]


async def test_missing_title_is_written_as_empty_cell(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"

    async with CSVStorage(path) as storage:
        await storage.save(record(1, title=None))

    assert read_rows(path)[0]["title"] == ""
    assert read_records(path)[0].title is None


async def test_rows_are_on_disk_after_each_batch(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    storage = CSVStorage(path, batch_size=2)

    for n in range(3):
        await storage.save(record(n))

    assert read_records(path) == [record(0), record(1)]
    await storage.close()
    assert read_records(path) == [record(0), record(1), record(2)]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1251"])
async def test_supports_encodings(tmp_path: Path, encoding: str) -> None:
    path = tmp_path / "out.csv"

    async with CSVStorage(path, encoding=encoding) as storage:
        await storage.save(record(1))

    assert read_records(path, encoding=encoding) == [record(1)]


async def test_utf8_sig_writes_bom_for_excel(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"

    async with CSVStorage(path, encoding="utf-8-sig"):
        pass

    assert path.read_bytes().startswith(b"\xef\xbb\xbf")


async def test_unencodable_record_is_dropped_and_the_rest_of_batch_saved(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"
    storage = CSVStorage(path, encoding="cp1251", batch_size=3)
    await storage.save(record(1))
    await storage.save(record(2, text="emoji 🚀"))

    with pytest.raises(StorageWriteError, match="dropped 1 of 3") as excinfo:
        await storage.save(record(3))
    await storage.close()

    assert isinstance(excinfo.value.__cause__, UnicodeEncodeError)
    assert read_records(path, encoding="cp1251") == [record(1), record(3)]
    assert storage.stats.saved == 2
    assert storage.stats.dropped == 1


async def test_errors_replace_substitutes_unencodable_chars(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"

    async with CSVStorage(path, encoding="cp1251", errors="replace") as storage:
        await storage.save(record(1, text="emoji 🚀"))

    assert read_records(path, encoding="cp1251")[0].text == "emoji ?"


async def test_custom_delimiter(tmp_path: Path) -> None:
    path = tmp_path / "out.csv"

    async with CSVStorage(path, delimiter=";") as storage:
        await storage.save(record(1, text="a;b,c"))

    assert path.read_text(encoding="utf-8").splitlines()[0] == ";".join(RECORD_FIELDS)
    assert read_records(path, delimiter=";") == [record(1, text="a;b,c")]


def test_encode_row_packs_nested_fields_as_json() -> None:
    row = encode_row(record(1))

    assert row["links"] == '["https://example.com/2"]'
    assert row["metadata"] == '{"title": null, "description": "desc", "keywords": ["a", "б"]}'


@pytest.mark.parametrize(
    ("column", "value", "message"),
    [
        ("links", "not json", "malformed"),
        ("metadata", "{broken", "malformed"),
        ("status_code", "two hundred", "malformed"),
    ],
)
def test_decode_row_rejects_corrupted_cells(column: str, value: str, message: str) -> None:
    row = {k: str(v) for k, v in encode_row(record(1)).items()}
    row[column] = value

    with pytest.raises(InvalidRecordError, match=message):
        decode_row(row)


def test_decode_row_reports_missing_column() -> None:
    row = {k: str(v) for k, v in encode_row(record(1)).items()}
    del row["links"]

    with pytest.raises(InvalidRecordError, match="missing column: links"):
        decode_row(row)
