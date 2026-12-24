import asyncio
import logging
from pathlib import Path
from types import TracebackType
from typing import Self

import aiohttp

from crawler.client import AsyncCrawler
from crawler.config import CrawlerConfig, StorageSettings
from crawler.logging_setup import setup_logging
from crawler.monitor import ProgressMonitor
from crawler.parser import ParsedPage
from crawler.report import ReportExporter
from crawler.retry import RetryStrategy
from crawler.sitemap import SitemapError, SitemapParser
from crawler.stats import CrawlerStats, StatsDict
from crawler.storage.base import DataStorage
from crawler.storage.csv_storage import CSVStorage
from crawler.storage.json_storage import JSONStorage
from crawler.storage.sqlite_storage import SQLiteStorage

logger = logging.getLogger(__name__)


class AdvancedCrawler:
    def __init__(
        self,
        config: CrawlerConfig,
        *,
        monitor: ProgressMonitor | None = None,
    ) -> None:
        self._config = config
        self._monitor = monitor
        self._stats = CrawlerStats()
        self._crawler = _build_crawler(config)

    @classmethod
    def from_config(
        cls, path: str | Path, *, configure_logging: bool = True, show_progress: bool = True
    ) -> Self:
        config = CrawlerConfig.from_file(path)
        # Logging is process-wide and normally the entry point's job. from_config is
        # that entry point for scripts like advanced_crawler_demo.py, which call nothing else;
        # setup_logging is idempotent, so a caller that already configured it is safe.
        if configure_logging:
            setup_logging(config.logging)
        logger.info("Loaded config from %s", path)
        return cls(config, monitor=ProgressMonitor() if show_progress else None)

    @property
    def config(self) -> CrawlerConfig:
        return self._config

    @property
    def stats(self) -> CrawlerStats:
        return self._stats

    @property
    def crawler(self) -> AsyncCrawler:
        return self._crawler

    async def crawl(self) -> dict[str, ParsedPage]:
        start_urls = await self._collect_start_urls()
        if not start_urls:
            raise ValueError("no start URLs: set start_urls in the config or pass --urls")

        crawl, filters = self._config.crawl, self._config.filters
        logger.info(
            "Starting crawl: %d start URL(s), max_pages=%d, max_depth=%d",
            len(start_urls),
            crawl.max_pages,
            crawl.max_depth,
        )
        self._stats.start()
        if self._monitor is not None:
            self._monitor.start(total=crawl.max_pages)
        try:
            return await self._crawler.crawl(
                start_urls,
                max_pages=crawl.max_pages,
                same_domain_only=filters.same_domain_only,
                include_patterns=filters.include_patterns,
                exclude_patterns=filters.exclude_patterns,
                on_progress=self._monitor,
                on_page=self._stats.record,
            )
        finally:
            # Also on failure or cancellation (Ctrl+C): partial stats are still worth reporting.
            self._stats.finish()
            if self._monitor is not None:
                self._monitor.finish()

    def get_stats(self) -> StatsDict:
        return self._stats.to_dict()

    def export_to_json(self, filename: str | Path) -> Path:
        path = self._exporter().export_to_json(filename)
        logger.info("Stats exported to %s", path)
        return path

    def export_to_html_report(self, filename: str | Path) -> Path:
        path = self._exporter().export_to_html_report(filename)
        logger.info("HTML report written to %s", path)
        return path

    def _exporter(self) -> ReportExporter:
        return ReportExporter(self.get_stats(), settings=settings_summary(self._config))

    async def close(self) -> None:
        await self._crawler.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def _collect_start_urls(self) -> list[str]:
        urls = list(self._config.start_urls)
        if self._config.sitemaps:
            urls += await self._fetch_sitemaps()
        return list(dict.fromkeys(urls))

    async def _fetch_sitemaps(self) -> list[str]:
        crawl = self._config.crawl
        timeout = aiohttp.ClientTimeout(
            total=crawl.total_timeout, connect=crawl.connect_timeout, sock_read=crawl.read_timeout
        )
        agent = crawl.user_agent if isinstance(crawl.user_agent, str) else crawl.user_agent[0]
        # A short-lived session of its own: sitemaps are read once, before the crawl,
        # and AsyncCrawler's session is an internal detail of the crawler.
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": agent}) as session:
            parser = SitemapParser(session)
            results = await asyncio.gather(
                *(_read_sitemap(parser, url) for url in self._config.sitemaps)
            )
        urls = [url for found in results for url in found]
        logger.info("Collected %d URL(s) from %d sitemap(s)", len(urls), len(self._config.sitemaps))
        return urls


async def _read_sitemap(parser: SitemapParser, url: str) -> list[str]:
    # A broken sitemap is a reason to crawl with fewer start URLs, not to abort:
    # start_urls and the other sitemaps are still worth crawling.
    try:
        return await parser.fetch_sitemap(url)
    except SitemapError as e:
        logger.warning("Could not read sitemap: %s", e)
        return []


def _build_crawler(config: CrawlerConfig) -> AsyncCrawler:
    crawl = config.crawl
    return AsyncCrawler(
        max_concurrent=crawl.max_concurrent,
        max_depth=crawl.max_depth,
        max_per_domain=crawl.max_per_domain,
        total_timeout=crawl.total_timeout,
        connect_timeout=crawl.connect_timeout,
        read_timeout=crawl.read_timeout,
        requests_per_second=crawl.rate_limit,
        per_domain_rate=crawl.per_domain_rate,
        min_delay=crawl.min_delay,
        jitter=crawl.jitter,
        respect_robots=crawl.respect_robots,
        user_agent=crawl.user_agent,
        retry_strategy=RetryStrategy(max_retries=crawl.max_retries),
        storage=build_storage(config.storage),
    )


def settings_summary(config: CrawlerConfig) -> dict[str, object]:
    crawl, filters, storage = config.crawl, config.filters, config.storage
    return {
        "Стартовые URL": config.start_urls,
        "Sitemaps": config.sitemaps,
        "max_pages": crawl.max_pages,
        "max_depth": crawl.max_depth,
        "max_concurrent": crawl.max_concurrent,
        "max_per_domain": crawl.max_per_domain,
        "rate_limit, запр/с": crawl.rate_limit,
        "respect_robots": crawl.respect_robots,
        "max_retries": crawl.max_retries,
        "same_domain_only": filters.same_domain_only,
        "include_patterns": filters.include_patterns,
        "exclude_patterns": filters.exclude_patterns,
        "Хранилище": f"{storage.format}: {storage.path}" if storage.enabled else None,
    }


def build_storage(settings: StorageSettings) -> DataStorage | None:
    if settings.path is None:
        return None
    match settings.format:
        case "json":
            return JSONStorage(settings.path, batch_size=settings.batch_size)
        case "csv":
            return CSVStorage(settings.path, batch_size=settings.batch_size)
        case "sqlite":
            return SQLiteStorage(settings.path, batch_size=settings.batch_size)
        case None:
            raise AssertionError("StorageSettings infers format whenever path is set")
