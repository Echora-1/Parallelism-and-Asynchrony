import csv
import io
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Unpack

from crawler.storage.base import StorageOptions
from crawler.storage.file_storage import FileStorage
from crawler.storage.record import RECORD_FIELDS, CrawlRecord, record_from_row, record_to_row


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
        return self._rows(record_to_row(r) for r in records)

    def _rows(self, rows: Iterable[Mapping[str, Any]]) -> str:
        buffer = io.StringIO()
        writer = csv.DictWriter(
            buffer, fieldnames=RECORD_FIELDS, delimiter=self._delimiter, extrasaction="raise"
        )
        writer.writerows(rows)
        return buffer.getvalue()


def record_from_csv_row(row: Mapping[str, str]) -> CrawlRecord:
    # CSV has no NULL: a missing title was written as an empty cell.
    return record_from_row({**row, "title": row.get("title") or None})
