import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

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


def read_array(path: Path) -> list[CrawlRecord]:
    return [record_from_dict(item) for item in json.loads(read_text(path))]


def test_indent_is_rejected_for_json_lines(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="indent"):
        JSONStorage(tmp_path / "out.jsonl", indent=2)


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


@pytest.mark.parametrize("indent", [None, 2])
async def test_array_is_valid_json_across_batches(tmp_path: Path, indent: int | None) -> None:
    path = tmp_path / "out.json"
    records = [record(n) for n in range(7)]

    async with JSONStorage(path, layout="array", indent=indent, batch_size=3) as storage:
        for r in records:
            await storage.save(r)

    assert read_array(path) == records


async def test_array_indent_formats_nested_records(tmp_path: Path) -> None:
    path = tmp_path / "out.json"

    async with JSONStorage(path, layout="array", indent=2) as storage:
        await storage.save(record(1))

    lines = read_text(path).splitlines()
    assert lines[0] == "["
    assert lines[1] == "  {"
    assert lines[2].startswith('    "url": ')
    assert lines[-1] == "]"


@pytest.mark.parametrize(("layout", "content"), [("lines", ""), ("array", "[]\n")])
async def test_empty_storage_leaves_valid_file(tmp_path: Path, layout: Any, content: str) -> None:
    path = tmp_path / "out.json"

    async with JSONStorage(path, layout=layout):
        pass

    assert read_text(path) == content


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


async def test_write_error_propagates_and_keeps_batch(tmp_path: Path) -> None:
    storage = JSONStorage(tmp_path, batch_size=1)  # a directory cannot be opened as a file

    with pytest.raises(IsADirectoryError):
        await storage.save(record(1))

    assert storage.pending == 1
    assert storage.written == 0
