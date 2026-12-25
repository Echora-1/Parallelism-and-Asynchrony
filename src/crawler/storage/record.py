import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from typing import Any

from crawler.parser import ParsedPage


class InvalidRecordError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class CrawlRecord:
    url: str
    title: str | None
    text: str
    links: tuple[str, ...]
    metadata: Mapping[str, Any]
    crawled_at: datetime
    status_code: int
    content_type: str

    def __post_init__(self) -> None:
        if self.crawled_at.tzinfo is None:
            raise InvalidRecordError("crawled_at must be timezone-aware")
        if not 100 <= self.status_code <= 599:
            raise InvalidRecordError(f"status_code out of range: {self.status_code}")


RECORD_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(CrawlRecord))
NESTED_FIELDS: tuple[str, ...] = ("links", "metadata")


def make_record(
    page: ParsedPage,
    *,
    status_code: int,
    content_type: str,
    crawled_at: datetime | None = None,
) -> CrawlRecord:
    # Deep copies: the record sits in a write buffer and must not see later edits to the page.
    return CrawlRecord(
        url=page["url"],
        title=page["title"],
        text=page["text"],
        links=tuple(page["links"]),
        metadata=copy.deepcopy(dict(page["metadata"])),
        crawled_at=crawled_at if crawled_at is not None else datetime.now(UTC),
        status_code=status_code,
        content_type=content_type,
    )


def record_to_dict(record: CrawlRecord) -> dict[str, Any]:
    return {
        "url": record.url,
        "title": record.title,
        "text": record.text,
        "links": list(record.links),
        "metadata": copy.deepcopy(dict(record.metadata)),
        "crawled_at": record.crawled_at.astimezone(UTC).isoformat(),
        "status_code": record.status_code,
        "content_type": record.content_type,
    }


def record_from_dict(data: Mapping[str, Any]) -> CrawlRecord:
    missing = [name for name in RECORD_FIELDS if name not in data]
    if missing:
        raise InvalidRecordError(f"missing fields: {', '.join(missing)}")

    title = data["title"]
    if title is not None and not isinstance(title, str):
        raise InvalidRecordError(f"title must be str or None, got {type(title).__name__}")

    links = _typed(data, "links", list)
    if not all(isinstance(link, str) for link in links):
        raise InvalidRecordError("links must contain only strings")

    try:
        crawled_at = datetime.fromisoformat(_typed(data, "crawled_at", str))
    except ValueError as e:
        raise InvalidRecordError(f"crawled_at is not ISO 8601: {data['crawled_at']!r}") from e

    status_code = data["status_code"]
    if isinstance(status_code, bool) or not isinstance(status_code, int):
        raise InvalidRecordError(f"status_code must be int, got {type(status_code).__name__}")

    return CrawlRecord(
        url=_typed(data, "url", str),
        title=title,
        text=_typed(data, "text", str),
        links=tuple(links),
        metadata=copy.deepcopy(_typed(data, "metadata", dict)),
        crawled_at=crawled_at,
        status_code=status_code,
        content_type=_typed(data, "content_type", str),
    )


def record_from_input(data: Mapping[str, Any]) -> CrawlRecord:
    unknown = [repr(key) for key in data if key not in RECORD_FIELDS]
    if unknown:
        raise InvalidRecordError(f"unknown fields: {', '.join(unknown)}")

    # Bring the lenient input to the stored format, so that record_from_dict
    # stays the single place where field types are checked.
    normalized = dict(data)
    normalized.setdefault("title", None)

    links = normalized.get("links", ())
    if isinstance(links, str | bytes) or not isinstance(links, Sequence):
        raise InvalidRecordError(f"links must be a sequence of strings, got {type(links).__name__}")
    normalized["links"] = list(links)

    metadata = normalized.get("metadata", {})
    if not isinstance(metadata, Mapping):
        raise InvalidRecordError(f"metadata must be a mapping, got {type(metadata).__name__}")
    normalized["metadata"] = dict(metadata)

    crawled_at = normalized.get("crawled_at")
    if "crawled_at" not in normalized:
        crawled_at = datetime.now(UTC)
    if isinstance(crawled_at, datetime):
        crawled_at = crawled_at.isoformat()
    elif not isinstance(crawled_at, str):
        raise InvalidRecordError(
            f"crawled_at must be datetime or ISO 8601 str, got {type(crawled_at).__name__}"
        )
    normalized["crawled_at"] = crawled_at

    return record_from_dict(normalized)


def to_record(value: CrawlRecord | Mapping[str, Any]) -> CrawlRecord:
    if isinstance(value, CrawlRecord):
        return value
    if isinstance(value, Mapping):
        return record_from_input(value)
    raise TypeError(f"expected CrawlRecord or a mapping, got {type(value).__name__}")


def record_to_row(record: CrawlRecord) -> dict[str, Any]:
    row = record_to_dict(record)
    for name in NESTED_FIELDS:
        row[name] = json.dumps(row[name], ensure_ascii=False)
    return row


def record_from_row(row: Mapping[str, Any]) -> CrawlRecord:
    data = dict(row)
    try:
        for name in NESTED_FIELDS:
            data[name] = json.loads(row[name])
        data["status_code"] = int(row["status_code"])
    except KeyError as e:
        raise InvalidRecordError(f"missing column: {e.args[0]}") from e
    except (TypeError, ValueError) as e:
        raise InvalidRecordError(f"malformed row: {e}") from e
    return record_from_dict(data)


def _typed[T](data: Mapping[str, Any], name: str, kind: type[T]) -> T:
    value = data[name]
    if not isinstance(value, kind):
        raise InvalidRecordError(f"{name} must be {kind.__name__}, got {type(value).__name__}")
    return value
