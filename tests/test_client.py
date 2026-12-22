import asyncio
import time

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pytest_aiohttp import AiohttpServer

from crawler.client import AsyncCrawler
from crawler.errors import (
    CrawlerError,
    NetworkError,
    PermanentError,
    RequestTimeoutError,
    ServerError,
)
from crawler.parser import HTMLParser, ParsedPage, empty_page

DELAY = 0.2

PAGE_HTML = """<html><head><title>Test page</title></head>
<body><h1>Hello</h1><a href="next">next</a><a href="/root">root</a>
<img src="pic.png" alt="pic"></body></html>"""


class ConcurrencyTracker:
    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0


def make_app(tracker: ConcurrencyTracker) -> web.Application:
    async def ok(request: web.Request) -> web.Response:
        return web.Response(text=f"hello from {request.path_qs}")

    async def not_found(request: web.Request) -> web.Response:
        return web.Response(status=404)

    async def server_error(request: web.Request) -> web.Response:
        return web.Response(status=500)

    async def slow(request: web.Request) -> web.Response:
        await asyncio.sleep(1)
        return web.Response(text="too late")

    async def delayed(request: web.Request) -> web.Response:
        tracker.active += 1
        tracker.max_active = max(tracker.max_active, tracker.active)
        try:
            await asyncio.sleep(DELAY)
        finally:
            tracker.active -= 1
        return web.Response(text="delayed")

    async def page(request: web.Request) -> web.Response:
        return web.Response(text=PAGE_HTML, content_type="text/html")

    async def redirect(request: web.Request) -> web.Response:
        raise web.HTTPFound("/section/page")

    async def json_api(request: web.Request) -> web.Response:
        return web.json_response({"title": "not html"})

    async def big_file(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "video/mp4"})
        await resp.prepare(request)
        await resp.write(b"\x00" * 1024)
        await asyncio.sleep(1)
        await resp.write(b"\x00" * 1024)
        return resp

    app = web.Application()
    app.add_routes(
        [
            web.get("/ok", ok),
            web.get("/404", not_found),
            web.get("/500", server_error),
            web.get("/slow", slow),
            web.get("/delayed", delayed),
            web.get("/section/page", page),
            web.get("/redirect", redirect),
            web.get("/api", json_api),
            web.get("/video", big_file),
        ]
    )
    return app


@pytest.fixture
def tracker() -> ConcurrencyTracker:
    return ConcurrencyTracker()


@pytest.fixture
async def server(aiohttp_server: AiohttpServer, tracker: ConcurrencyTracker) -> TestServer:
    return await aiohttp_server(make_app(tracker))


def url(server: TestServer, path: str) -> str:
    return str(server.make_url(path))


async def test_fetch_url_returns_body(server: TestServer) -> None:
    async with AsyncCrawler() as crawler:
        assert await crawler.fetch_url(url(server, "/ok")) == "hello from /ok"


@pytest.mark.parametrize("status", [404, 500])
async def test_fetch_url_raises_on_http_error(server: TestServer, status: int) -> None:
    async with AsyncCrawler() as crawler:
        with pytest.raises(CrawlerError) as exc_info:
            await crawler.fetch_url(url(server, f"/{status}"))
    assert exc_info.value.status == status
    assert isinstance(exc_info.value, PermanentError if status == 404 else ServerError)
    assert isinstance(exc_info.value.__cause__, aiohttp.ClientResponseError)


async def test_fetch_url_raises_on_unreachable_host(unused_tcp_port: int) -> None:
    async with AsyncCrawler() as crawler:
        with pytest.raises(NetworkError) as exc_info:
            await crawler.fetch_url(f"http://127.0.0.1:{unused_tcp_port}/")
    assert isinstance(exc_info.value.__cause__, aiohttp.ClientConnectorError)


async def test_fetch_url_raises_on_timeout(server: TestServer) -> None:
    async with AsyncCrawler(read_timeout=0.1) as crawler:
        with pytest.raises(RequestTimeoutError):
            await crawler.fetch_url(url(server, "/slow"))


async def test_fetch_urls_skips_failed_urls(server: TestServer, unused_tcp_port: int) -> None:
    good = [url(server, "/ok?1"), url(server, "/ok?2")]
    bad = [
        url(server, "/404"),
        url(server, "/500"),
        url(server, "/slow"),
        f"http://127.0.0.1:{unused_tcp_port}/",
    ]

    async with AsyncCrawler(read_timeout=0.1) as crawler:
        results = await crawler.fetch_urls(good + bad)

    assert results == {
        good[0]: "hello from /ok?1",
        good[1]: "hello from /ok?2",
    }


async def test_fetch_urls_empty_list() -> None:
    async with AsyncCrawler() as crawler:
        assert await crawler.fetch_urls([]) == {}


async def test_fetch_urls_deduplicates(server: TestServer, tracker: ConcurrencyTracker) -> None:
    target = url(server, "/delayed")
    async with AsyncCrawler() as crawler:
        results = await crawler.fetch_urls([target, target, target])

    assert results == {target: "delayed"}
    assert tracker.max_active == 1


async def test_concurrency_is_limited(server: TestServer, tracker: ConcurrencyTracker) -> None:
    urls = [url(server, f"/delayed?{i}") for i in range(10)]
    async with AsyncCrawler(max_concurrent=3) as crawler:
        results = await crawler.fetch_urls(urls)

    assert len(results) == 10
    assert 2 <= tracker.max_active <= 3


async def test_fetch_urls_propagates_unexpected_errors(
    server: TestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = url(server, "/ok?broken")
    crawler = AsyncCrawler()
    original_fetch_url = crawler.fetch_url

    async def fetch_url_with_bug(target: str) -> str:
        if target == broken:
            raise KeyError("bug")
        return await original_fetch_url(target)

    monkeypatch.setattr(crawler, "fetch_url", fetch_url_with_bug)

    async with crawler:
        with pytest.raises(ExceptionGroup) as exc_info:
            await crawler.fetch_urls([url(server, "/ok"), broken])

    assert exc_info.group_contains(KeyError)


async def test_parallel_is_faster_than_sequential(server: TestServer) -> None:
    urls = [url(server, f"/delayed?{i}") for i in range(5)]

    async with AsyncCrawler(max_concurrent=5) as crawler:
        start = time.perf_counter()
        for u in urls:
            await crawler.fetch_url(u)
        sequential = time.perf_counter() - start

        start = time.perf_counter()
        await crawler.fetch_urls(urls)
        parallel = time.perf_counter() - start

    assert sequential >= len(urls) * DELAY
    assert parallel < sequential / 2


async def test_manual_close_without_context_manager(server: TestServer) -> None:
    crawler = AsyncCrawler()
    try:
        assert await crawler.fetch_url(url(server, "/ok")) == "hello from /ok"
    finally:
        await crawler.close()


async def test_close_is_idempotent() -> None:
    crawler = AsyncCrawler()
    await crawler.close()
    await crawler.close()


async def test_fetch_after_close_raises(server: TestServer) -> None:
    crawler = AsyncCrawler()
    await crawler.close()
    with pytest.raises(RuntimeError, match="closed"):
        await crawler.fetch_url(url(server, "/ok"))


async def test_fetch_and_parse(server: TestServer) -> None:
    target = url(server, "/section/page")
    async with AsyncCrawler() as crawler:
        page = await crawler.fetch_and_parse(target)

    assert page["url"] == target
    assert page["title"] == "Test page"
    assert page["text"] == "Hello next root"
    assert page["links"] == [url(server, "/section/next"), url(server, "/root")]
    assert page["images"] == [{"src": url(server, "/section/pic.png"), "alt": "pic"}]
    assert page["errors"] == []


async def test_fetch_and_parse_resolves_links_after_redirect(server: TestServer) -> None:
    original = url(server, "/redirect")
    async with AsyncCrawler() as crawler:
        page = await crawler.fetch_and_parse(original)

    assert page["url"] == original
    assert page["links"] == [url(server, "/section/next"), url(server, "/root")]


async def test_fetch_and_parse_skips_non_html(server: TestServer) -> None:
    target = url(server, "/api")
    async with AsyncCrawler() as crawler:
        page = await crawler.fetch_and_parse(target)

    expected = empty_page(target)
    expected["errors"] = ["content-type: application/json"]
    assert page == expected


async def test_fetch_and_parse_does_not_download_non_html_body(server: TestServer) -> None:
    target = url(server, "/video")
    async with AsyncCrawler() as crawler:
        start = time.perf_counter()
        page = await crawler.fetch_and_parse(target)
        elapsed = time.perf_counter() - start

    expected = empty_page(target)
    expected["errors"] = ["content-type: video/mp4"]
    assert page == expected
    assert elapsed < 0.5


async def test_fetch_url_still_downloads_any_content_type(server: TestServer) -> None:
    async with AsyncCrawler() as crawler:
        assert await crawler.fetch_url(url(server, "/api")) == '{"title": "not html"}'


@pytest.mark.parametrize("status", [404, 500])
async def test_fetch_and_parse_raises_on_http_error(server: TestServer, status: int) -> None:
    async with AsyncCrawler() as crawler:
        with pytest.raises(CrawlerError) as exc_info:
            await crawler.fetch_and_parse(url(server, f"/{status}"))
    assert exc_info.value.status == status


async def test_fetch_and_parse_uses_injected_parser(server: TestServer) -> None:
    calls: list[tuple[str, str]] = []

    class RecordingParser(HTMLParser):
        async def parse_html(self, html: str, url: str) -> ParsedPage:
            calls.append((html, url))
            return await super().parse_html(html, url)

    async with AsyncCrawler(parser=RecordingParser()) as crawler:
        await crawler.fetch_and_parse(url(server, "/redirect"))

    assert calls == [(PAGE_HTML, url(server, "/section/page"))]


def test_invalid_max_concurrent() -> None:
    with pytest.raises(ValueError, match="max_concurrent"):
        AsyncCrawler(max_concurrent=0)
