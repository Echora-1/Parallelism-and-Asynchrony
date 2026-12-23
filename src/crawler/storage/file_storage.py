from abc import abstractmethod
from collections.abc import Sequence
from pathlib import Path

import aiofiles
import aiofiles.os
from aiofiles.threadpool.text import AsyncTextIOWrapper

from crawler.storage.base import DataStorage
from crawler.storage.record import CrawlRecord


class FileStorage(DataStorage):
    def __init__(
        self,
        path: str | Path,
        *,
        encoding: str = "utf-8",
        errors: str = "strict",
        newline: str | None = None,
        batch_size: int = 100,
    ) -> None:
        super().__init__(batch_size=batch_size)
        self._path = Path(path)
        self._encoding = encoding
        self._errors = errors
        self._newline = newline
        self._file: AsyncTextIOWrapper | None = None
        self._written = 0

    @property
    def path(self) -> Path:
        return self._path

    @property
    def written(self) -> int:
        return self._written

    @abstractmethod
    def _render(self, records: Sequence[CrawlRecord]) -> str: ...

    def _preamble(self) -> str:
        return ""

    async def _write_batch(self, records: Sequence[CrawlRecord]) -> None:
        text = self._render(records)
        file = await self._open()
        await file.write(text)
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
            file = await aiofiles.open(
                self._path, "w", encoding=self._encoding, errors=self._errors, newline=self._newline
            )
            try:
                if preamble := self._preamble():
                    await file.write(preamble)
            except BaseException:
                await file.close()
                raise
            self._file = file
        return self._file
