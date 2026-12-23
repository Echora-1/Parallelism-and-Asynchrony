import json
from collections.abc import Sequence
from pathlib import Path

import aiofiles
import aiofiles.os
from aiofiles.threadpool.text import AsyncTextIOWrapper

from crawler.storage.base import DataStorage
from crawler.storage.record import CrawlRecord, record_to_dict


class JSONStorage(DataStorage):
    def __init__(self, path: str | Path, *, batch_size: int = 100) -> None:
        super().__init__(batch_size=batch_size)
        self._path = Path(path)
        self._file: AsyncTextIOWrapper | None = None
        self._written = 0

    @property
    def path(self) -> Path:
        return self._path

    @property
    def written(self) -> int:
        return self._written

    async def _write_batch(self, records: Sequence[CrawlRecord]) -> None:
        file = await self._open()
        await file.write(_render(records))
        # Push Python's buffer to the OS: a killed process then loses only the unflushed batch.
        await file.flush()
        self._written += len(records)

    async def _close(self) -> None:
        file = await self._open()
        self._file = None
        await file.close()

    async def _open(self) -> AsyncTextIOWrapper:
        if self._file is None:
            await aiofiles.os.makedirs(self._path.parent, exist_ok=True)
            self._file = await aiofiles.open(self._path, "w", encoding="utf-8")
        return self._file


def _render(records: Sequence[CrawlRecord]) -> str:
    return "".join(f"{json.dumps(record_to_dict(r), ensure_ascii=False)}\n" for r in records)
