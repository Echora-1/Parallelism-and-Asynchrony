import asyncio
import logging
import time
from types import TracebackType
from typing import NamedTuple, Self

import aiohttp

from crawler.parser import HTMLParser, ParsedPage, empty_page

logger = logging.getLogger(__name__)

HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})


class FetchResult(NamedTuple):
    text: str
    final_url: str
    content_type: str


class UnsupportedContentTypeError(Exception):
    def __init__(self, url: str, content_type: str) -> None:
        super().__init__(f"Unsupported content type {content_type!r} for {url}")
        self.url = url
        self.content_type = content_type


class AsyncCrawler:
    def __init__(
        self,
        max_concurrent: int = 10,
        *,
        total_timeout: float = 30.0,
        connect_timeout: float = 10.0,
        read_timeout: float = 10.0,
        limit_per_host: int = 0,
        parser: HTMLParser | None = None,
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
        self._parser = parser if parser is not None else HTMLParser()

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
        result = await self._fetch(url)
        return result.text

    async def fetch_and_parse(self, url: str) -> ParsedPage:
        try:
            result = await self._fetch(url, allowed_types=HTML_CONTENT_TYPES)
        except UnsupportedContentTypeError as e:
            logger.warning("Not HTML (%s): %s", e.content_type, url)
            page = empty_page(url)
            page["errors"].append(f"content-type: {e.content_type}")
            return page

        page = await self._parser.parse_html(result.text, result.final_url)
        page["url"] = url
        return page

    async def _fetch(self, url: str, *, allowed_types: frozenset[str] | None = None) -> FetchResult:
        session = self._get_session()
        async with self._semaphore:
            logger.info("Fetching %s", url)
            start = time.perf_counter()
            try:
                async with session.get(url) as resp:
                    resp.raise_for_status()
                    content_type = resp.content_type
                    if allowed_types is not None and content_type not in allowed_types:
                        raise UnsupportedContentTypeError(url, content_type)
                    text = await resp.text(errors="replace")
                    final_url = str(resp.url)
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
                return FetchResult(text, final_url, content_type)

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
