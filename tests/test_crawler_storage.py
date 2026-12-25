"""Интеграция AsyncCrawler с хранилищами на локальном сайте.

/          → /a, /b, /missing (404), /data.json (не HTML)
/a         → /partial
/b
/partial   отвечает 203: в записи должен оказаться реальный код ответа
"""

import asyncio
import json
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pytest_aiohttp import AiohttpServer

from crawler.client import AsyncCrawler
from crawler.storage.base import DataStorage
from crawler.storage.json_storage import JSONStorage
from crawler.storage.record import CrawlRecord, record_from_dict
from crawler.storage.sqlite_storage import SQLiteStorage

LINKS = {
    "/": ["/a", "/b", "/missing", "/data.json"],
    "/a": ["/partial"],
    "/b": [],
    "/partial": [],
}
HTML_PAGES = {"/", "/a", "/b", "/partial"}


def make_app() -> web.Application:
    async def page(request: web.Request) -> web.Response:
        body = "".join(f'<a href="{h}">{h}</a>' for h in LINKS[request.path])
        return web.Response(
            text=f"<html><head><title>Page {request.path}</title></head><body>{body}</body></html>",
            content_type="text/html",
            status=203 if request.path == "/partial" else 200,
        )

    async def data(request: web.Request) -> web.Response:
        return web.json_response({"not": "html"})

    app = web.Application()
    app.add_routes([web.get(path, page) for path in LINKS])
    app.add_routes([web.get("/data.json", data)])
    return app


@pytest.fixture
async def server(aiohttp_server: AiohttpServer) -> TestServer:
    return await aiohttp_server(make_app())


def url(server: TestServer, path: str) -> str:
    return str(server.make_url(path))


def path_of(server: TestServer, full_url: str) -> str:
    return full_url.removeprefix(str(server.make_url("/")).rstrip("/")) or "/"


class RecordingStorage(DataStorage):
    def __init__(self, *, batch_size: int = 100) -> None:
        super().__init__(batch_size=batch_size)
        self.records: list[CrawlRecord] = []

    async def _write_batch(self, records: Sequence[CrawlRecord]) -> None:
        self.records.extend(records)


class BrokenStorage(DataStorage):
    def __init__(self, error: Exception) -> None:
        super().__init__(batch_size=1)
        self.error = error

    async def _write_batch(self, records: Sequence[CrawlRecord]) -> None:
        raise self.error


async def test_every_processed_page_is_saved_with_response_facts(server: TestServer) -> None:
    storage = RecordingStorage(batch_size=1)

    async with AsyncCrawler(storage=storage) as crawler:
        pages = await crawler.crawl([url(server, "/")])

    by_path = {path_of(server, r.url): r for r in storage.records}
    assert set(by_path) == HTML_PAGES == {path_of(server, u) for u in pages}
    assert by_path["/a"].title == "Page /a"
    assert by_path["/a"].status_code == 200
    assert by_path["/partial"].status_code == 203
    assert {r.content_type for r in storage.records} == {"text/html"}
    assert by_path["/"].links == tuple(
        url(server, p) for p in ["/a", "/b", "/missing", "/data.json"]
    )


async def test_crawl_flushes_storage_before_returning(server: TestServer) -> None:
    storage = RecordingStorage(batch_size=100)
    crawler = AsyncCrawler(storage=storage)
    try:
        await crawler.crawl([url(server, "/")])

        assert len(storage.records) == len(HTML_PAGES)
        assert storage.buffered == 0
        assert not storage.closed
    finally:
        await crawler.close()


async def test_close_closes_storage(server: TestServer) -> None:
    storage = RecordingStorage()

    async with AsyncCrawler(storage=storage) as crawler:
        await crawler.crawl([url(server, "/")])

    assert storage.closed
    assert crawler.storage is None


async def test_crawler_without_storage_still_works(server: TestServer) -> None:
    async with AsyncCrawler() as crawler:
        pages = await crawler.crawl([url(server, "/")])

    assert {path_of(server, u) for u in pages} == HTML_PAGES
    assert crawler.storage is None


@pytest.mark.parametrize(
    "error",
    [ValueError("cannot encode"), RuntimeError("bug in storage")],
    ids=["storage-error", "unexpected-error"],
)
async def test_failing_storage_does_not_stop_the_crawl(
    server: TestServer, error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    storage = BrokenStorage(error)

    async with AsyncCrawler(storage=storage) as crawler:
        pages = await crawler.crawl([url(server, "/")])

    assert {path_of(server, u) for u in pages} == HTML_PAGES
    assert all(path_of(server, u) not in HTML_PAGES for u in crawler.failed_urls)
    assert storage.stats.dropped == len(HTML_PAGES)
    assert "Storage error while saving" in caplog.text


async def test_unexpected_exception_in_save_is_logged_not_raised(
    server: TestServer, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = RecordingStorage()

    async def explode(record: CrawlRecord) -> None:
        raise KeyError("bug")

    monkeypatch.setattr(storage, "save", explode)

    async with AsyncCrawler(storage=storage) as crawler:
        pages = await crawler.crawl([url(server, "/")])

    assert {path_of(server, u) for u in pages} == HTML_PAGES
    assert "Unexpected error while saving" in caplog.text


CHAIN = [f"/c{n}" for n in range(5)]


def make_chain_app() -> web.Application:
    async def page(request: web.Request) -> web.Response:
        i = CHAIN.index(request.path)
        link = f'<a href="{CHAIN[i + 1]}">next</a>' if i + 1 < len(CHAIN) else ""
        return web.Response(text=f"<html><body>{link}</body></html>", content_type="text/html")

    app = web.Application()
    app.add_routes([web.get(path, page) for path in CHAIN])
    return app


class YieldingStorage(RecordingStorage):
    async def _write_batch(self, records: Sequence[CrawlRecord]) -> None:
        await asyncio.sleep(0)  # a real backend gives control away while it writes
        await super()._write_batch(records)


async def test_write_in_progress_does_not_end_the_crawl_early(
    aiohttp_server: AiohttpServer,
) -> None:
    # Every page has a single link and the queue is empty while it is being saved:
    # idle workers must keep waiting for its links instead of deciding the crawl is over.
    # The budget is below the number of workers, so workers that quit early take it with them.
    chain = await aiohttp_server(make_chain_app())
    storage = YieldingStorage(batch_size=1)

    async with AsyncCrawler(storage=storage, max_depth=len(CHAIN)) as crawler:
        pages = await crawler.crawl([url(chain, CHAIN[0])], max_pages=10)

    assert sorted(path_of(chain, u) for u in pages) == CHAIN
    assert len(storage.records) == len(CHAIN)


async def test_json_storage_end_to_end(server: TestServer, tmp_path: Path) -> None:
    path = tmp_path / "results.jsonl"

    async with AsyncCrawler(storage=JSONStorage(path, batch_size=2)) as crawler:
        await crawler.crawl([url(server, "/")])

    lines = path.read_text(encoding="utf-8").splitlines()
    records = [record_from_dict(json.loads(line)) for line in lines]
    assert {path_of(server, r.url) for r in records} == HTML_PAGES


async def test_sqlite_storage_end_to_end_across_two_crawls(
    server: TestServer, tmp_path: Path
) -> None:
    path = tmp_path / "crawl.db"

    async with AsyncCrawler(storage=SQLiteStorage(path)) as crawler:
        await crawler.crawl([url(server, "/b")])
        await crawler.crawl([url(server, "/")])

    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT url, status_code FROM pages ORDER BY url").fetchall()
    assert {path_of(server, u) for u, _ in rows} == HTML_PAGES
    assert len(rows) == len(HTML_PAGES)  # /b crawled twice, stored once
