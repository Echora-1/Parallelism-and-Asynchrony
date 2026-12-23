import json
from collections.abc import Sequence
from pathlib import Path
from typing import Unpack

from crawler.storage.base import StorageOptions
from crawler.storage.file_storage import FileStorage
from crawler.storage.record import CrawlRecord, record_to_dict


class JSONStorage(FileStorage):
    def __init__(self, path: str | Path, **options: Unpack[StorageOptions]) -> None:
        super().__init__(path, encoding="utf-8", **options)

    def _render(self, records: Sequence[CrawlRecord]) -> str:
        return "".join(f"{json.dumps(record_to_dict(r), ensure_ascii=False)}\n" for r in records)
