import asyncio
import logging
import time
from collections.abc import Callable, Iterable, Mapping, Set
from dataclasses import dataclass
from types import TracebackType
from typing import NamedTuple, Self
from urllib.parse import urlparse

import aiohttp

from crawler.filters import URLFilter
from crawler.parser import HTMLParser, ParsedPage, empty_page
from crawler.semaphores import SemaphoreManager
from crawler.url_queue import CrawlerQueue

logger = logging.getLogger(__name__)

HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})

# How many workers per global slot. A worker waiting on a busy domain cannot use
# free global slots, so spare workers are needed; otherwise head-of-line blocking
# just moves from the semaphores to the workers.
WORKERS_PER_SLOT = 2


class FetchResult(NamedTuple):
    text: str
    final_url: str
    content_type: str


class UnsupportedContentTypeError(Exception):
    def __init__(self, url: str, content_type: str) -> None:
        super().__init__(f"Unsupported content type {content_type!r} for {url}")
        self.url = url
        self.content_type = content_type


class CrawlProgress(NamedTuple):
    processed: int
    failed: int
    queued: int
    in_progress: int
    elapsed: float
    pages_per_sec: float


type ProgressCallback = Callable[[CrawlProgress], None]


@dataclass
class _CrawlState:
    queue: CrawlerQueue
    url_filter: URLFilter
    budget: int
    started_at: float


class AsyncCrawler:
    def __init__(
        self,
        max_concurrent: int = 10,
        *,
        max_depth: int = 2,
        max_per_domain: int | None = None,
        total_timeout: float = 30.0,
        connect_timeout: float = 10.0,
        read_timeout: float = 10.0,
        limit_per_host: int = 0,
        parser: HTMLParser | None = None,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError(f"max_concurrent must be >= 1, got {max_concurrent}")
        if max_depth < 0:
            raise ValueError(f"max_depth must be >= 0, got {max_depth}")

        self._max_concurrent = max_concurrent
        self._max_depth = max_depth
        self._timeout = aiohttp.ClientTimeout(
            total=total_timeout,
            connect=connect_timeout,
            sock_read=read_timeout,
        )
        self._limit_per_host = limit_per_host
        self._parser = parser if parser is not None else HTMLParser()

        self._semaphores = SemaphoreManager(
            global_limit=max_concurrent,
            per_domain_limit=max_per_domain if max_per_domain is not None else max_concurrent,
        )

        self._queue = CrawlerQueue()
        self._crawl: _CrawlState | None = None

        self._session: aiohttp.ClientSession | None = None
        self._closed = False

    @property
    def visited_urls(self) -> Set[str]:
        return self._queue.visited_urls

    @property
    def processed_urls(self) -> Mapping[str, ParsedPage]:
        return self._queue.processed_urls

    @property
    def failed_urls(self) -> Mapping[str, str]:
        return self._queue.failed_urls

    def progress(self) -> CrawlProgress:
        stats = self._queue.get_stats()
        elapsed = time.perf_counter() - self._crawl.started_at if self._crawl else 0.0
        done = stats["processed"] + stats["failed"]
        return CrawlProgress(
            processed=stats["processed"],
            failed=stats["failed"],
            queued=stats["queued"],
            in_progress=stats["in_progress"],
            elapsed=elapsed,
            pages_per_sec=done / elapsed if elapsed > 0 else 0.0,
        )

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

        return await self._parse(result, url)

    async def _parse(self, result: FetchResult, url: str) -> ParsedPage:
        page = await self._parser.parse_html(result.text, result.final_url)
        page["url"] = url
        return page

    async def _fetch(self, url: str, *, allowed_types: frozenset[str] | None = None) -> FetchResult:
        session = self._get_session()
        if urlparse(url).hostname is None:
            raise aiohttp.InvalidURL(url)

        async with self._semaphores.acquire(url):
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

    async def crawl(
        self,
        start_urls: list[str],
        max_pages: int = 100,
        *,
        same_domain_only: bool = False,
        include_patterns: Iterable[str] = (),
        exclude_patterns: Iterable[str] = (),
        on_progress: ProgressCallback | None = None,
        progress_interval: float = 1.0,
    ) -> dict[str, ParsedPage]:
        if max_pages < 1:
            raise ValueError(f"max_pages must be >= 1, got {max_pages}")
        if self._crawl is not None:
            raise RuntimeError("crawl() is already running on this AsyncCrawler")

        queue = CrawlerQueue()
        for url in start_urls:
            if not queue.add_url(url, depth=0):
                logger.warning("Skipping start URL %r: invalid or duplicate", url)

        self._queue = queue
        self._crawl = _CrawlState(
            queue=queue,
            url_filter=URLFilter(
                start_urls,
                same_domain_only=same_domain_only,
                include_patterns=include_patterns,
                exclude_patterns=exclude_patterns,
            ),
            budget=max_pages,
            started_at=time.perf_counter(),
        )
        report = on_progress if on_progress is not None else _log_progress
        try:
            await self._run_workers(self._crawl, report, progress_interval)
            report(self.progress())
        finally:
            self._crawl = None

        logger.info(
            "Crawl finished: %d processed, %d failed, %d seen",
            len(queue.processed_urls),
            len(queue.failed_urls),
            len(queue.visited_urls),
        )
        return dict(queue.processed_urls)

    async def _run_workers(
        self, state: _CrawlState, report: ProgressCallback, interval: float
    ) -> None:
        done = asyncio.Event()
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self._report_progress(report, interval, done))
            try:
                async with asyncio.TaskGroup() as workers:
                    for _ in range(self._max_concurrent * WORKERS_PER_SLOT):
                        workers.create_task(self._crawl_worker(state))
            finally:
                done.set()

    async def _report_progress(
        self, report: ProgressCallback, interval: float, done: asyncio.Event
    ) -> None:
        while not done.is_set():
            try:
                async with asyncio.timeout(interval):
                    await done.wait()
            except TimeoutError:
                report(self.progress())

    async def _crawl_worker(self, state: _CrawlState) -> None:
        while state.budget > 0:
            state.budget -= 1
            item = await state.queue.get_next()
            if item is None:
                return
            url, depth = item
            await self._crawl_page(state, url, depth)

    async def _crawl_page(self, state: _CrawlState, url: str, depth: int) -> None:
        queue = state.queue
        try:
            result = await self._fetch(url, allowed_types=HTML_CONTENT_TYPES)
            page = await self._parse(result, url)
        except UnsupportedContentTypeError as e:
            queue.mark_failed(url, f"not HTML: {e.content_type}")
            return
        except aiohttp.ClientResponseError as e:
            queue.mark_failed(url, f"HTTP {e.status}")
            return
        except TimeoutError:
            queue.mark_failed(url, "timeout")
            return
        except aiohttp.ClientError as e:
            queue.mark_failed(url, f"{type(e).__name__}: {e}")
            return
        except Exception as e:
            logger.exception("Unexpected error while crawling %s", url)
            queue.mark_failed(url, f"{type(e).__name__}: {e}")
            return

        queue.mark_processed(url, page)

        if depth >= self._max_depth:
            return
        for link in page["links"]:
            if state.url_filter(link):
                queue.add_url(link, depth=depth + 1)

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


def _log_progress(p: CrawlProgress) -> None:
    logger.info(
        "Progress: %d processed, %d queued, %d in progress, %d failed, %.1f pages/s",
        p.processed,
        p.queued,
        p.in_progress,
        p.failed,
        p.pages_per_sec,
    )
