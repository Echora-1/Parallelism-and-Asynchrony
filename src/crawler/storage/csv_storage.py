import csv
import io
import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Unpack

from crawler.storage.base import StorageOptions
from crawler.storage.file_storage import FileStorage
from crawler.storage.record import (
    RECORD_FIELDS,
    CrawlRecord,
    InvalidRecordError,
    record_to_dict,
)

NESTED_FIELDS = ("links", "metadata")


class CSVStorage(FileStorage):
    def __init__(
        self,
        path: str | Path,
        *,
        encoding: str = "utf-8",
        errors: str = "strict",
        delimiter: str = ",",
        **options: Unpack[StorageOptions],
    ) -> None:
        # newline="" is required by the csv module: it writes \r\n itself and quotes
        # newlines inside fields, so the file object must not translate them again.
        super().__init__(path, encoding=encoding, errors=errors, newline="", **options)
        self._delimiter = delimiter

    def _preamble(self) -> str:
        return self._rows([dict(zip(RECORD_FIELDS, RECORD_FIELDS, strict=True))])

    def _render(self, records: Sequence[CrawlRecord]) -> str:
        return self._rows(encode_row(r) for r in records)

    def _rows(self, rows: Iterable[Mapping[str, Any]]) -> str:
        buffer = io.StringIO()
        writer = csv.DictWriter(
            buffer, fieldnames=RECORD_FIELDS, delimiter=self._delimiter, extrasaction="raise"
        )
        writer.writerows(rows)
        return buffer.getvalue()


def encode_row(record: CrawlRecord) -> dict[str, Any]:
    row = record_to_dict(record)
    for name in NESTED_FIELDS:
        row[name] = json.dumps(row[name], ensure_ascii=False)
    return row


def decode_row(row: Mapping[str, str]) -> dict[str, Any]:
    data: dict[str, Any] = dict(row)
    try:
        data["title"] = row["title"] or None
        for name in NESTED_FIELDS:
            data[name] = json.loads(row[name])
        data["status_code"] = int(row["status_code"])
    except KeyError as e:
        raise InvalidRecordError(f"missing column: {e.args[0]}") from e
    except ValueError as e:
        raise InvalidRecordError(f"malformed CSV row: {e}") from e
    return data
