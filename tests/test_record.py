import json
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from crawler.parser import empty_page
from crawler.storage.record import (
    RECORD_FIELDS,
    CrawlRecord,
    InvalidRecordError,
    make_record,
    record_from_dict,
    record_from_row,
    record_to_dict,
    record_to_row,
)

URL = "https://example.com/a"
MOMENT = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def make(**overrides: Any) -> CrawlRecord:
    values: dict[str, Any] = {
        "url": URL,
        "title": "Заголовок",
        "text": 'Line one, "quoted"\nline two; semicolon\ttab',
        "links": ("https://example.com/b", "https://example.com/c?q=1&x=2"),
        "metadata": {"title": "Заголовок", "description": None, "keywords": ["a", "b"]},
        "crawled_at": MOMENT,
        "status_code": 200,
        "content_type": "text/html",
    }
    values.update(overrides)
    return CrawlRecord(**values)


def test_fields_match_the_standard_format() -> None:
    assert RECORD_FIELDS == (
        "url",
        "title",
        "text",
        "links",
        "metadata",
        "crawled_at",
        "status_code",
        "content_type",
    )


def test_record_is_immutable() -> None:
    record = make()

    with pytest.raises(FrozenInstanceError):
        record.url = "https://other.example"  # type: ignore[misc]


def test_rejects_naive_crawled_at() -> None:
    with pytest.raises(InvalidRecordError, match="timezone-aware"):
        make(crawled_at=datetime(2026, 12, 23, 10, 0))


@pytest.mark.parametrize("code", [0, 99, 600])
def test_rejects_impossible_status_code(code: int) -> None:
    with pytest.raises(InvalidRecordError, match="status_code"):
        make(status_code=code)


def test_make_record_takes_page_fields_and_response_facts() -> None:
    page = empty_page(URL)
    page["title"] = "Title"
    page["text"] = "Body"
    page["links"] = ["https://example.com/b"]
    page["images"] = [{"src": "https://example.com/i.png", "alt": None}]

    record = make_record(page, status_code=200, content_type="text/html", crawled_at=MOMENT)

    assert record == CrawlRecord(
        url=URL,
        title="Title",
        text="Body",
        links=("https://example.com/b",),
        metadata={"title": None, "description": None, "keywords": []},
        crawled_at=MOMENT,
        status_code=200,
        content_type="text/html",
    )


def test_make_record_defaults_crawled_at_to_now_in_utc() -> None:
    before = datetime.now(UTC)
    record = make_record(empty_page(URL), status_code=200, content_type="text/html")
    after = datetime.now(UTC)

    assert before <= record.crawled_at <= after
    assert record.crawled_at.tzinfo is UTC


def test_make_record_is_isolated_from_later_page_changes() -> None:
    page = empty_page(URL)
    page["links"] = ["https://example.com/b"]
    page["metadata"]["keywords"] = ["a"]

    record = make_record(page, status_code=200, content_type="text/html", crawled_at=MOMENT)
    page["links"].append("https://example.com/late")
    page["metadata"]["keywords"].append("late")

    assert record.links == ("https://example.com/b",)
    assert record.metadata["keywords"] == ["a"]


def test_to_dict_is_json_serializable_with_primitives_only() -> None:
    data = record_to_dict(make())

    assert list(data) == list(RECORD_FIELDS)
    assert data["crawled_at"] == "2026-12-23T10:00:00+00:00"
    assert isinstance(data["links"], list)
    json.dumps(data, ensure_ascii=False)


def test_to_dict_normalizes_crawled_at_to_utc() -> None:
    msk = timezone(timedelta(hours=3))
    data = record_to_dict(make(crawled_at=datetime(2026, 12, 23, 13, 0, tzinfo=msk)))

    assert data["crawled_at"] == "2026-12-23T10:00:00+00:00"


@pytest.mark.parametrize(
    "record",
    [
        make(),
        make(title=None),
        make(title="", text="", links=(), metadata={}),
        make(text="emoji 🚀, null \x00 byte, CRLF\r\nend"),
    ],
    ids=["full", "no-title", "empty", "special-chars"],
)
def test_round_trip_through_json_preserves_record(record: CrawlRecord) -> None:
    encoded = json.dumps(record_to_dict(record), ensure_ascii=False)

    assert record_from_dict(json.loads(encoded)) == record


def test_from_dict_reports_missing_fields() -> None:
    data = record_to_dict(make())
    del data["text"]
    del data["status_code"]

    with pytest.raises(InvalidRecordError, match="text, status_code"):
        record_from_dict(data)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("url", 42, "url must be str"),
        ("title", 42, "title must be str or None"),
        ("links", "https://example.com/b", "links must be list"),
        ("links", ["ok", 42], "only strings"),
        ("metadata", [], "metadata must be dict"),
        ("crawled_at", "yesterday", "not ISO 8601"),
        ("crawled_at", "2026-12-23T10:00:00", "timezone-aware"),
        ("status_code", "200", "status_code must be int"),
        ("status_code", True, "status_code must be int"),
    ],
)
def test_from_dict_rejects_corrupted_values(field: str, value: Any, message: str) -> None:
    data = record_to_dict(make())
    data[field] = value

    with pytest.raises(InvalidRecordError, match=message):
        record_from_dict(data)


def test_record_to_row_packs_nested_fields_as_json() -> None:
    row = record_to_row(make())

    assert row["links"] == '["https://example.com/b", "https://example.com/c?q=1&x=2"]'
    assert row["metadata"] == '{"title": "Заголовок", "description": null, "keywords": ["a", "b"]}'


@pytest.mark.parametrize(
    ("column", "value", "message"),
    [
        ("links", "not json", "malformed"),
        ("metadata", "{broken", "malformed"),
        ("status_code", "two hundred", "malformed"),
    ],
)
def test_record_from_row_rejects_corrupted_cells(column: str, value: str, message: str) -> None:
    row = {k: str(v) for k, v in record_to_row(make()).items()}
    row[column] = value

    with pytest.raises(InvalidRecordError, match=message):
        record_from_row(row)


def test_record_from_row_reports_missing_column() -> None:
    row = {k: str(v) for k, v in record_to_row(make()).items()}
    del row["links"]

    with pytest.raises(InvalidRecordError, match="missing column: links"):
        record_from_row(row)


@pytest.mark.parametrize("title", [None, ""])
def test_record_from_row_accepts_native_sql_types(title: str | None) -> None:
    row = record_to_row(make(title=title))  # SQLite returns int and NULL, not strings

    assert record_from_row(row) == make(title=title)


def test_record_from_row_rejects_null_nested_field() -> None:
    row = record_to_row(make())
    row["links"] = None

    with pytest.raises(InvalidRecordError, match="malformed row"):
        record_from_row(row)
