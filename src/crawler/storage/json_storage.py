import json
import textwrap
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import aiofiles
import aiofiles.os
from aiofiles.threadpool.text import AsyncTextIOWrapper

from crawler.storage.base import DataStorage
from crawler.storage.record import CrawlRecord, record_to_dict

type JSONLayout = Literal["lines", "array"]


class JSONStorage(DataStorage):
    def __init__(
        self,
        path: str | Path,
        *,
        layout: JSONLayout = "lines",
        indent: int | None = None,
        batch_size: int = 100,
    ) -> None:
        super().__init__(batch_size=batch_size)
        if layout == "lines" and indent is not None:
            raise ValueError("indent requires layout='array': JSON Lines keeps one record per line")
        self._path = Path(path)
        self._layout = layout
        self._indent = indent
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
        await file.write(self._render(records))
        # Push Python's buffer to the OS: a killed process then loses only the unflushed batch.
        await file.flush()
        self._written += len(records)

    async def _close(self) -> None:
        file = await self._open()
        try:
            if self._layout == "array":
                await file.write("\n]\n" if self._written else "[]\n")
        finally:
            self._file = None
            await file.close()

    def _render(self, records: Sequence[CrawlRecord]) -> str:
        items = [
            json.dumps(record_to_dict(r), ensure_ascii=False, indent=self._indent) for r in records
        ]
        if self._layout == "lines":
            return "".join(f"{item}\n" for item in items)
        if self._indent is not None:
            items = [textwrap.indent(item, " " * self._indent) for item in items]
        return ("[\n" if self._written == 0 else ",\n") + ",\n".join(items)

    async def _open(self) -> AsyncTextIOWrapper:
        if self._file is None:
            await aiofiles.os.makedirs(self._path.parent, exist_ok=True)
            self._file = await aiofiles.open(self._path, "w", encoding="utf-8")
        return self._file
