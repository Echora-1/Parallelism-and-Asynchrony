import asyncio
import logging
import time
from types import TracebackType
from typing import Self

import aiohttp

logger = logging.getLogger(__name__)


class AsyncCrawler:
    def __init__(
        self,
        max_concurrent: int = 10,
        *,
        total_timeout: float = 30.0,
        connect_timeout: float = 10.0,
        read_timeout: float = 10.0,
        limit_per_host: int = 0,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError(f"max_concurrent must be >= 1, got {max_concurrent}")

        self._max_concurrent = max_concurrent
        self._timeout = aiohttp.ClientTimeout(
            total=total_timeout,
            connect=connect_timeout,
            sock_read=read_timeout,
        )
        self._limit_per_host = limit_per_host

        self._semaphore = asyncio.Semaphore(max_concurrent)

        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    def _get_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise RuntimeError("AsyncCrawler is closed")

        if self._session is None:
            connector = aiohttp.TCPConnector(
                limit=self._max_concurrent,
                limit_per_host=self._limit_per_host,
            )
            self._session = aiohttp.ClientSession(
                timeout=self._timeout,
                connector=connector,
            )
        return self._session

    async def fetch_url(self, url: str) -> str:
        session = self._get_session()
        async with self._semaphore:
            logger.info("Fetching %s", url)
            start = time.perf_counter()
            try:
                async with session.get(url) as resp:
                    resp.raise_for_status()
                    text = await resp.text(errors="replace")
            except aiohttp.ClientResponseError as e:
                logger.warning("HTTP %d for %s: %s", e.status, url, e.message)
                raise
            except TimeoutError:
                elapsed = time.perf_counter() - start
                logger.warning("Timeout for %s after %.2fs", url, elapsed)
                raise
            except aiohttp.ClientError as e:
                logger.warning("Network error for %s: %s: %s", url, type(e).__name__, e)
                raise
            else:
                elapsed = time.perf_counter() - start
                logger.info("Fetched %s: %d chars in %.2fs", url, len(text), elapsed)
                return text

    async def fetch_urls(self, urls: list[str]) -> dict[str, str]:
        unique_urls = list(dict.fromkeys(urls))

        async with asyncio.TaskGroup() as tg:
            tasks = {url: tg.create_task(self._fetch_or_none(url)) for url in unique_urls}

        results = {url: text for url, task in tasks.items() if (text := task.result()) is not None}
        logger.info("Fetched %d/%d URLs successfully", len(results), len(unique_urls))
        return results

    async def _fetch_or_none(self, url: str) -> str | None:
        try:
            return await self.fetch_url(url)
        except (aiohttp.ClientError, TimeoutError):
            return None

    async def close(self) -> None:
        self._closed = True
        session, self._session = self._session, None
        if session is not None:
            await session.close()

    async def __aenter__(self) -> Self:
        self._get_session()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()
