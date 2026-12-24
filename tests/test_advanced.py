import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pytest_aiohttp import AiohttpServer

from crawler import AdvancedCrawler, CrawlerConfig
from crawler.advanced import build_storage
from crawler.config import StorageSettings
from crawler.logging_setup import reset_logging
from crawler.monitor import ProgressMonitor
from crawler.storage.csv_storage import CSVStorage
from crawler.storage.json_storage import JSONStorage
from crawler.storage.readers import read_records
from crawler.storage.sqlite_storage import SQLiteStorage

# / → /a, /b, /skip/x ; /a → /a/1 ; /b → /missing (404)
LINKS: dict[str, list[str]] = {
    "/": ["/a", "/b", "/skip/x"],
    "/a": ["/a/1"],
    "/b": ["/missing"],
    "/a/1": [],
    "/skip/x": [],
}


@pytest.fixture
async def server(aiohttp_server: AiohttpServer) -> TestServer:
    async def page(request: web.Request) -> web.Response:
        body = "".join(f'<a href="{h}">{h}</a>' for h in LINKS[request.path])
        return web.Response(
            text=f"<html><head><title>{request.path}</title></head><body>{body}</body></html>",
            content_type="text/html",
        )

    async def sitemap(request: web.Request) -> web.Response:
        locs = "".join(f"<url><loc>{request.url.with_path(p)}</loc></url>" for p in ("/a", "/a/1"))
        return web.Response(
            text=f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</urlset>',
            content_type="application/xml",
        )

    app = web.Application()
    app.add_routes([web.get(path, page) for path in LINKS])
    app.add_routes([web.get("/sitemap.xml", sitemap)])
    return await aiohttp_server(app)


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    reset_logging()


def url(server: TestServer, path: str = "/") -> str:
    return str(server.make_url(path))


def make_config(server: TestServer, **sections: Any) -> CrawlerConfig:
    data: dict[str, Any] = {"start_urls": [url(server)], **sections}
    return CrawlerConfig.from_dict(data)


def write_config(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


async def test_crawl_and_stats(server: TestServer) -> None:
    async with AdvancedCrawler(make_config(server)) as crawler:
        pages = await crawler.crawl()

    stats = crawler.get_stats()
    assert stats["total_pages"] == 6
    assert stats["successful"] == len(pages) == 5
    assert stats["failed"] == 1
    assert stats["status_codes"] == {"200": 5, "404": 1}
    assert stats["finished_at"] is not None


async def test_config_values_reach_the_crawl(server: TestServer) -> None:
    config = make_config(
        server,
        crawl={"max_depth": 1, "max_pages": 10},
        filters={"exclude_patterns": ["/skip/"]},
    )
    async with AdvancedCrawler(config) as crawler:
        pages = await crawler.crawl()

    assert {p.removeprefix(url(server).rstrip("/")) for p in pages} == {"/", "/a", "/b"}


async def test_max_pages_from_config(server: TestServer) -> None:
    config = make_config(server, crawl={"max_pages": 2, "max_concurrent": 1})
    async with AdvancedCrawler(config) as crawler:
        await crawler.crawl()

    assert crawler.get_stats()["total_pages"] == 2


async def test_from_config_saves_pages_and_writes_log(server: TestServer, tmp_path: Path) -> None:
    path = write_config(
        tmp_path,
        {
            "start_urls": [url(server)],
            "storage": {"path": "out/pages.jsonl"},
            "logging": {"level": "WARNING", "file": "logs/crawler.log"},
        },
    )

    crawler = AdvancedCrawler.from_config(path)
    await crawler.crawl()
    await crawler.close()
    for handler in logging.getLogger().handlers:
        handler.flush()

    saved = [record.url async for record in read_records(tmp_path / "out/pages.jsonl")]
    assert len(saved) == crawler.get_stats()["successful"]
    log_text = (tmp_path / "logs/crawler.log").read_text(encoding="utf-8")
    assert "Starting crawl" in log_text
    assert "Crawl finished" in log_text


async def test_from_config_can_leave_logging_alone(tmp_path: Path) -> None:
    root = logging.getLogger()
    handlers_before = list(root.handlers)

    AdvancedCrawler.from_config(write_config(tmp_path, {}), configure_logging=False)

    assert root.handlers == handlers_before


async def test_export_stats_and_report(server: TestServer, tmp_path: Path) -> None:
    async with AdvancedCrawler(make_config(server)) as crawler:
        await crawler.crawl()

    json_path = crawler.export_to_json(tmp_path / "stats.json")
    html_path = crawler.export_to_html_report(tmp_path / "report.html")

    assert json.loads(json_path.read_text(encoding="utf-8")) == crawler.get_stats()
    html = html_path.read_text(encoding="utf-8")
    assert "Параметры запуска" in html
    assert url(server) in html  # start URL from the config
    assert "127.0.0.1" in html  # top domain


async def test_progress_monitor_follows_the_crawl(server: TestServer) -> None:
    stream = io.StringIO()
    monitor = ProgressMonitor(stream, live=False)
    async with AdvancedCrawler(make_config(server), monitor=monitor) as crawler:
        await crawler.crawl()

    last = stream.getvalue().splitlines()[-1]
    assert "100%" in last
    assert "6/6 стр" in last
    assert "ошибок 1" in last


async def test_no_start_urls_is_an_error() -> None:
    async with AdvancedCrawler(CrawlerConfig()) as crawler:
        with pytest.raises(ValueError, match="no start URLs"):
            await crawler.crawl()


async def test_duplicate_start_urls_are_crawled_once(server: TestServer) -> None:
    config = CrawlerConfig(start_urls=(url(server), url(server)), crawl=make_config(server).crawl)
    async with AdvancedCrawler(config) as crawler:
        await crawler.crawl()

    assert crawler.get_stats()["successful"] == 5


async def test_sitemap_urls_are_crawled(server: TestServer) -> None:
    config = CrawlerConfig.from_dict(
        {"sitemaps": [url(server, "/sitemap.xml")], "crawl": {"max_depth": 0}}
    )
    async with AdvancedCrawler(config) as crawler:
        pages = await crawler.crawl()

    assert set(pages) == {url(server, "/a"), url(server, "/a/1")}


async def test_sitemap_and_start_urls_are_merged(server: TestServer) -> None:
    config = CrawlerConfig.from_dict(
        {
            "start_urls": [url(server, "/a")],
            "sitemaps": [url(server, "/sitemap.xml")],
            "crawl": {"max_depth": 0},
        }
    )
    async with AdvancedCrawler(config) as crawler:
        pages = await crawler.crawl()

    assert set(pages) == {url(server, "/a"), url(server, "/a/1")}
    assert crawler.get_stats()["total_pages"] == 2  # /a is in both, crawled once


async def test_broken_sitemap_does_not_stop_crawl(
    server: TestServer, caplog: pytest.LogCaptureFixture
) -> None:
    config = CrawlerConfig.from_dict(
        {
            "start_urls": [url(server, "/b")],
            "sitemaps": [url(server, "/missing-sitemap.xml"), url(server, "/sitemap.xml")],
            "crawl": {"max_depth": 0},
        }
    )
    async with AdvancedCrawler(config) as crawler:
        pages = await crawler.crawl()

    assert set(pages) == {url(server, "/b"), url(server, "/a"), url(server, "/a/1")}
    assert "Could not read sitemap" in caplog.text


async def test_stats_are_finished_when_crawl_fails(
    server: TestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("crawl failed")

    async with AdvancedCrawler(make_config(server)) as crawler:
        monkeypatch.setattr(crawler.crawler, "crawl", boom)
        with pytest.raises(RuntimeError):
            await crawler.crawl()

    assert crawler.stats.finished_at is not None


async def test_second_crawl_starts_stats_from_zero(server: TestServer) -> None:
    async with AdvancedCrawler(make_config(server)) as crawler:
        await crawler.crawl()
        first = crawler.get_stats()
        await crawler.crawl()
        second = crawler.get_stats()

    assert second["total_pages"] == first["total_pages"]


async def test_crawl_after_close_fails(server: TestServer) -> None:
    crawler = AdvancedCrawler(make_config(server))
    await crawler.close()

    with pytest.raises(RuntimeError, match="closed"):
        await crawler.crawl()


@pytest.mark.parametrize(
    ("path", "expected"),
    [("r.jsonl", JSONStorage), ("r.csv", CSVStorage), ("r.db", SQLiteStorage)],
)
def test_build_storage_picks_backend(tmp_path: Path, path: str, expected: type) -> None:
    storage = build_storage(StorageSettings(path=tmp_path / path, batch_size=5))

    assert isinstance(storage, expected)


def test_build_storage_disabled() -> None:
    assert build_storage(StorageSettings()) is None
