import asyncio
import logging
import math
import time
from collections.abc import Callable, Iterable, Mapping, Sequence, Set
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from enum import StrEnum
from types import TracebackType
from typing import NamedTuple, Self
from urllib.parse import urlparse

import aiohttp

from crawler.circuit_breaker import CircuitBreaker
from crawler.error_stats import ErrorStats
from crawler.errors import (
    CrawlerError,
    PermanentError,
    RequestTimeoutError,
    UnsupportedContentTypeError,
    classify,
)
from crawler.filters import URLFilter
from crawler.parser import HTMLParser, ParsedPage, empty_page
from crawler.rate_limiter import RateLimiter
from crawler.rate_stats import RateStats
from crawler.retry import GiveUpEvent, RetryEvent, RetryStrategy, SuccessEvent
from crawler.robots import RobotsParser
from crawler.semaphores import SemaphoreManager
from crawler.storage.base import DataStorage, StorageError
from crawler.storage.record import make_record
from crawler.timeouts import TimeoutEscalator
from crawler.url_queue import CrawlerQueue
from crawler.user_agents import DEFAULT_USER_AGENT, UserAgentProvider

logger = logging.getLogger(__name__)

HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})
RATE_WINDOW_SEC = 10.0

# How many workers per global slot. A worker waiting on a busy domain cannot use
# free global slots, so spare workers are needed; otherwise head-of-line blocking
# just moves from the semaphores to the workers.
WORKERS_PER_SLOT = 2


class FetchResult(NamedTuple):
    text: str
    final_url: str
    content_type: str
    status_code: int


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


class PageOutcome(StrEnum):
    SUCCESS = "success"
    FAILED = "failed"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class PageEvent:
    url: str
    outcome: PageOutcome
    status: int | None
    elapsed: float
    depth: int
    error_type: str | None = None
    error: str | None = None


type PageCallback = Callable[[PageEvent], None]


@dataclass
class _CrawlState:
    queue: CrawlerQueue
    url_filter: URLFilter
    budget: int
    started_at: float
    on_page: PageCallback | None = None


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
        retry_strategy: RetryStrategy | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        storage: DataStorage | None = None,
    ) -> None:
        if max_concurrent < 1:
            raise ValueError(f"max_concurrent must be >= 1, got {max_concurrent}")
        if max_depth < 0:
            raise ValueError(f"max_depth must be >= 0, got {max_depth}")
        for name, value in (("min_delay", min_delay), ("jitter", jitter)):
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
        self._retry = retry_strategy if retry_strategy is not None else RetryStrategy(max_retries=0)
        self._breaker = circuit_breaker
        self._storage = storage
        self._rate_stats = RateStats(RATE_WINDOW_SEC)
        self._error_stats = ErrorStats()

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
    def storage(self) -> DataStorage | None:
        return self._storage

    @property
    def rate_stats(self) -> RateStats:
        return self._rate_stats

    @property
    def error_stats(self) -> ErrorStats:
        return self._error_stats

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
            raise PermanentError(url, "URL has no host")
        await self._check_robots(url, domain)

        escalator = TimeoutEscalator(self._timeout, self._retry.policy_for(RequestTimeoutError))

        async def attempt() -> FetchResult:
            with escalator.track() as timeout:
                return await self._fetch_once(session, url, domain, allowed_types, timeout)

        return await self._retry_for(url).execute_with_retry(attempt)

    def _guard(self, url: str) -> AbstractContextManager[None]:
        return self._breaker.guard(url) if self._breaker is not None else nullcontext()

    def _retry_for(self, url: str) -> RetryStrategy:
        def on_success(event: SuccessEvent) -> None:
            self._error_stats.record_success(event)
            if event.attempts > 1:
                logger.info(
                    "Fetched %s after %d attempts (%.2fs spent on retries)",
                    url,
                    event.attempts,
                    event.retry_time,
                )

        return self._retry.with_hooks(
            on_retry=self._on_retry, on_giveup=self._on_giveup, on_success=on_success
        )

    def _on_retry(self, event: RetryEvent) -> None:
        self._error_stats.record_retry(event)
        error = event.error
        logger.warning(
            "Retry %d/%d for %s in %.2fs after %s: %s",
            event.retry,
            event.max_retries,
            error.url,
            event.delay,
            type(error).__name__,
            error.message,
        )

    def _on_giveup(self, event: GiveUpEvent) -> None:
        self._error_stats.record_giveup(event)
        error = event.error
        if event.exhausted:
            logger.error(
                "Gave up on %s after %d attempt(s): %s: %s",
                error.url,
                event.attempts,
                type(error).__name__,
                error.message,
            )
        else:
            logger.warning(
                "Failed %s after %d attempt(s), not retryable: %s: %s",
                error.url,
                event.attempts,
                type(error).__name__,
                error.message,
            )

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
        request_timeout: aiohttp.ClientTimeout | None = None,
    ) -> FetchResult:
        # Wait for the rate limit before taking a semaphore slot: a request sleeping
        # out its delay must not hold a concurrency slot that other domains could use.
        await self._rate_limiter.acquire(domain)
        async with self._semaphores.acquire(url):
            # Ask the circuit breaker only once the slot is ours: a request that queued
            # on the semaphore must see a circuit that opened while it was waiting.
            with self._guard(url):
                return await self._request(session, url, allowed_types, request_timeout)

    async def _request(
        self,
        session: aiohttp.ClientSession,
        url: str,
        allowed_types: frozenset[str] | None,
        request_timeout: aiohttp.ClientTimeout | None,
    ) -> FetchResult:
        self._rate_stats.record_request(time.monotonic())
        logger.debug("Fetching %s", url)
        start = time.perf_counter()
        headers = {"User-Agent": self._user_agents.next()}
        timeout = request_timeout if request_timeout is not None else self._timeout
        try:
            async with session.get(url, headers=headers, timeout=timeout) as resp:
                resp.raise_for_status()
                content_type = resp.content_type
                if allowed_types is not None and content_type not in allowed_types:
                    raise UnsupportedContentTypeError(url, content_type, status=resp.status)
                text = await resp.text(errors="replace")
                final_url = str(resp.url)
                status_code = resp.status
        except (aiohttp.ClientError, TimeoutError) as e:
            error = classify(e, url)
            if error is None:
                raise
            elapsed = time.perf_counter() - start
            logger.debug("Attempt for %s failed after %.2fs: %s", url, elapsed, error)
            raise error from e
        else:
            elapsed = time.perf_counter() - start
            logger.debug("Fetched %s: %d chars in %.2fs", url, len(text), elapsed)
            return FetchResult(text, final_url, content_type, status_code)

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
        except (CrawlerError, RobotsDisallowedError):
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
        on_page: PageCallback | None = None,
    ) -> dict[str, ParsedPage]:
        if max_pages < 1:
            raise ValueError(f"max_pages must be >= 1, got {max_pages}")
        # Without this check the error surfaces per page, in _fetch: every start URL
        # would be recorded as a failure and the crawl would "succeed" with no pages.
        if self._closed:
            raise RuntimeError("AsyncCrawler is closed")
        if self._crawl is not None:
            raise RuntimeError("crawl() is already running on this AsyncCrawler")

        queue = CrawlerQueue()
        for url in start_urls:
            if not queue.add_url(url, depth=0):
                logger.warning("Skipping start URL %r: invalid or duplicate", url)

        self._queue = queue
        self._rate_stats = RateStats(RATE_WINDOW_SEC)
        self._error_stats = ErrorStats()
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
            on_page=on_page,
        )
        report = on_progress if on_progress is not None else _log_progress
        try:
            await self._run_workers(self._crawl, report, progress_interval)
            report(self.progress())
        finally:
            self._crawl = None
            await self._flush_storage()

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
            url = await state.queue.get_next()
            if url is None:
                return
            if not await self._crawl_page(state, url, state.queue.depth_of(url)):
                state.budget += 1  # a page blocked by robots.txt is not a fetched page

    async def _crawl_page(self, state: _CrawlState, url: str, depth: int) -> bool:
        queue = state.queue
        start = time.perf_counter()

        def notify(
            outcome: PageOutcome,
            status: int | None,
            error: BaseException | None = None,
            reason: str | None = None,
        ) -> None:
            if state.on_page is None:
                return
            event = PageEvent(
                url=url,
                outcome=outcome,
                status=status,
                elapsed=time.perf_counter() - start,
                depth=depth,
                error_type=type(error).__name__ if error is not None else None,
                error=reason,
            )
            # A listener is an observer: a bug in it must not kill the worker and,
            # through the TaskGroup, the whole crawl.
            try:
                state.on_page(event)
            except Exception:
                logger.exception("on_page callback failed for %s", url)

        try:
            result = await self._fetch(url, allowed_types=HTML_CONTENT_TYPES)
            page = await self._parse(result, url)
        except RobotsDisallowedError:
            queue.mark_blocked(url)
            notify(PageOutcome.BLOCKED, None)
            return False
        except CrawlerError as e:
            reason = _failure_reason(e)
            queue.mark_failed(url, reason)
            notify(PageOutcome.FAILED, e.status, e, reason)
            return True
        except Exception as e:
            logger.exception("Unexpected error while crawling %s", url)
            reason = f"{type(e).__name__}: {e}"
            queue.mark_failed(url, reason)
            notify(PageOutcome.FAILED, None, e, reason)
            return True

        notify(PageOutcome.SUCCESS, result.status_code)
        await self._store(result, page)

        if depth < self._max_depth:
            for link in page["links"]:
                if state.url_filter(link):
                    queue.add_url(link, depth=depth + 1)
        # Finish the URL only after its links are queued: idle workers end the crawl as
        # soon as the queue is empty with nothing in progress, and _store() may suspend.
        queue.mark_processed(url, page)
        return True

    async def _store(self, result: FetchResult, page: ParsedPage) -> None:
        if self._storage is None:
            return
        # Saving is best effort: the page is already fetched and parsed, and a failing
        # backend must not stop the crawl. DataStorage logs and counts its own failures.
        try:
            record = make_record(
                page, status_code=result.status_code, content_type=result.content_type
            )
            await self._storage.save(record)
        except StorageError as e:
            # The error may concern other buffered records: this page only triggered the flush.
            logger.warning("Storage error while saving %s: %s", page["url"], e)
        except Exception:
            logger.exception("Unexpected error while saving %s", page["url"])

    async def _flush_storage(self) -> None:
        if self._storage is None or self._storage.closed:
            return
        try:
            await self._storage.flush()
        except StorageError as e:
            logger.warning("Could not flush storage after crawl: %s", e)
        except Exception:
            logger.exception("Unexpected error while flushing storage")

    async def close(self) -> None:
        self._closed = True
        storage, self._storage = self._storage, None
        if storage is not None:
            try:
                await storage.close()
            except Exception:
                logger.exception("Failed to close storage cleanly")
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


def _failure_reason(error: CrawlerError) -> str:
    if isinstance(error, UnsupportedContentTypeError):
        return f"not HTML: {error.content_type}"
    if isinstance(error, RequestTimeoutError):
        return "timeout"
    if error.status is not None:
        return f"HTTP {error.status}"
    return f"{type(error).__name__}: {error.message}"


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
