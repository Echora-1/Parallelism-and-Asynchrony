import asyncio
import logging
import math
import time
from collections.abc import Callable, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from types import TracebackType
from typing import NamedTuple, Self
from urllib.parse import urlparse

import aiohttp

from crawler.delays import backoff
from crawler.filters import URLFilter
from crawler.parser import HTMLParser, ParsedPage, empty_page
from crawler.rate_limiter import RateLimiter
from crawler.rate_stats import RateStats
from crawler.robots import RobotsParser
from crawler.semaphores import SemaphoreManager
from crawler.url_queue import CrawlerQueue
from crawler.user_agents import UserAgentProvider

logger = logging.getLogger(__name__)

HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
DEFAULT_USER_AGENT = "AsyncCrawler/0.1"
RATE_WINDOW_SEC = 10.0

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


class RobotsDisallowedError(Exception):
    def __init__(self, url: str) -> None:
        super().__init__(f"Disallowed by robots.txt: {url}")
        self.url = url


class CrawlProgress(NamedTuple):
    processed: int
    failed: int
    queued: int
    in_progress: int
    elapsed: float
    pages_per_sec: float
    blocked: int = 0
    requests_per_sec: float = 0.0
    avg_interval: float = 0.0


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
        requests_per_second: float | None = None,
        per_domain_rate: bool = True,
        min_delay: float = 0.0,
        jitter: float = 0.0,
        respect_robots: bool = False,
        user_agent: str | Sequence[str] = DEFAULT_USER_AGENT,
        max_retries: int = 0,
        backoff_base: float = 0.5,
        backoff_cap: float = 30.0,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError(f"max_concurrent must be >= 1, got {max_concurrent}")
        if max_depth < 0:
            raise ValueError(f"max_depth must be >= 0, got {max_depth}")
        if max_retries < 0:
            raise ValueError(f"max_retries must be >= 0, got {max_retries}")
        for name, value in (
            ("min_delay", min_delay),
            ("jitter", jitter),
            ("backoff_base", backoff_base),
            ("backoff_cap", backoff_cap),
        ):
            if not (math.isfinite(value) and value >= 0):
                raise ValueError(f"{name} must be a non-negative finite number, got {value!r}")

        self._max_concurrent = max_concurrent
        self._max_depth = max_depth
        self._total_timeout = total_timeout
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
        self._rate_limiter = RateLimiter(
            requests_per_second, per_domain_rate, min_interval=min_delay, jitter=jitter
        )
        self._user_agents = UserAgentProvider(user_agent)
        self._respect_robots = respect_robots
        self._robots: RobotsParser | None = None
        self._crawl_delay_checked: set[str] = set()
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._backoff_cap = backoff_cap
        self._rate_stats = RateStats(RATE_WINDOW_SEC)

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

    @property
    def blocked_urls(self) -> Set[str]:
        return self._queue.blocked_urls

    @property
    def rate_stats(self) -> RateStats:
        return self._rate_stats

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
            blocked=stats["blocked"],
            requests_per_sec=self._rate_stats.current_requests_per_sec,
            avg_interval=self._rate_stats.avg_interval,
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
                headers={"User-Agent": self._user_agents.primary},
            )
            if self._respect_robots:
                self._robots = RobotsParser(
                    self._session,
                    user_agent=self._user_agents.primary,
                    timeout=self._total_timeout,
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
        domain = urlparse(url).hostname
        if domain is None:
            raise aiohttp.InvalidURL(url)
        await self._check_robots(url, domain)

        attempt = 0
        while True:
            try:
                return await self._fetch_once(session, url, domain, allowed_types)
            except (aiohttp.ClientError, TimeoutError) as e:
                delay = self._retry_delay(e, attempt)
                if delay is None:
                    raise
            attempt += 1
            logger.warning(
                "Retrying %s in %.2fs (retry %d of %d)", url, delay, attempt, self._max_retries
            )
            await asyncio.sleep(delay)

    async def _check_robots(self, url: str, domain: str) -> None:
        if self._robots is None:
            return
        if not await self._robots.is_allowed(url):
            logger.info("Blocked by robots.txt: %s", url)
            self._rate_stats.record_blocked(url)
            raise RobotsDisallowedError(url)

        if domain not in self._crawl_delay_checked:
            self._crawl_delay_checked.add(domain)
            delay = self._robots.get_crawl_delay(url)
            if delay is not None:
                logger.info("Using Crawl-delay %.2fs for %s", delay, domain)
                self._rate_limiter.set_min_interval(domain, delay)

    async def _fetch_once(
        self,
        session: aiohttp.ClientSession,
        url: str,
        domain: str,
        allowed_types: frozenset[str] | None,
    ) -> FetchResult:
        # Wait for the rate limit before taking a semaphore slot: a request sleeping
        # out its delay must not hold a concurrency slot that other domains could use.
        await self._rate_limiter.acquire(domain)
        async with self._semaphores.acquire(url):
            self._rate_stats.record_request(time.monotonic())
            logger.info("Fetching %s", url)
            start = time.perf_counter()
            headers = {"User-Agent": self._user_agents.next()}
            try:
                async with session.get(url, headers=headers) as resp:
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

    def _retry_delay(self, error: Exception, attempt: int) -> float | None:
        if attempt >= self._max_retries:
            return None
        delay = backoff(attempt, self._backoff_base, self._backoff_cap)

        if isinstance(error, aiohttp.ClientResponseError):
            if error.status not in RETRYABLE_STATUSES:
                return None
            retry_after = _parse_retry_after(error.headers)
            if retry_after is not None:
                delay = min(max(delay, retry_after), self._backoff_cap)
            return delay
        if isinstance(error, TimeoutError | aiohttp.ClientConnectionError):
            return delay
        return None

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
        except (aiohttp.ClientError, TimeoutError, RobotsDisallowedError):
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
        self._rate_stats = RateStats(RATE_WINDOW_SEC)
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
            "Crawl finished: %d processed, %d failed, %d blocked, %d seen",
            len(queue.processed_urls),
            len(queue.failed_urls),
            len(queue.blocked_urls),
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
            if not await self._crawl_page(state, url, depth):
                state.budget += 1  # a page blocked by robots.txt is not a fetched page

    async def _crawl_page(self, state: _CrawlState, url: str, depth: int) -> bool:
        queue = state.queue
        try:
            result = await self._fetch(url, allowed_types=HTML_CONTENT_TYPES)
            page = await self._parse(result, url)
        except RobotsDisallowedError:
            queue.mark_blocked(url)
            return False
        except UnsupportedContentTypeError as e:
            queue.mark_failed(url, f"not HTML: {e.content_type}")
            return True
        except aiohttp.ClientResponseError as e:
            queue.mark_failed(url, f"HTTP {e.status}")
            return True
        except TimeoutError:
            queue.mark_failed(url, "timeout")
            return True
        except aiohttp.ClientError as e:
            queue.mark_failed(url, f"{type(e).__name__}: {e}")
            return True
        except Exception as e:
            logger.exception("Unexpected error while crawling %s", url)
            queue.mark_failed(url, f"{type(e).__name__}: {e}")
            return True

        queue.mark_processed(url, page)

        if depth < self._max_depth:
            for link in page["links"]:
                if state.url_filter(link):
                    queue.add_url(link, depth=depth + 1)
        return True

    async def close(self) -> None:
        self._closed = True
        robots, self._robots = self._robots, None
        if robots is not None:
            await robots.close()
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


def _parse_retry_after(headers: Mapping[str, str] | None) -> float | None:
    value = headers.get("Retry-After") if headers is not None else None
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None  # the HTTP-date form is not supported
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _log_progress(p: CrawlProgress) -> None:
    logger.info(
        "Progress: %d processed, %d queued, %d in progress, %d failed, %d blocked, "
        "%.1f pages/s, %.1f req/s",
        p.processed,
        p.queued,
        p.in_progress,
        p.failed,
        p.blocked,
        p.pages_per_sec,
        p.requests_per_sec,
    )
