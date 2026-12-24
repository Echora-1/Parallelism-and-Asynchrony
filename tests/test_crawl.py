"""Интеграционные тесты AsyncCrawler.crawl на локальном сайте.

Структура сайта (глубина от "/"):

    /                     0  → /a, /b, /data.json, http://localhost:<port>/ext
    /a                    1  → /a/1, /b (дубликат), / (дубликат)
    /b                    1  → /missing (404), /private/secret
    /data.json            1  не HTML
    /ext                  1  другой хост (localhost вместо 127.0.0.1)
    /a/1                  2  → /a/1/deep
    /private/secret       2
    /missing              2  404
    /a/1/deep             3
"""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pytest_aiohttp import AiohttpServer

import crawler.errors
from crawler.client import AsyncCrawler, CrawlProgress, PageEvent, PageOutcome
from crawler.errors import CrawlerError
from crawler.filters import URLFilter
from crawler.parser import HTMLParser, ParsedPage
from crawler.stats import CrawlerStats

LINKS: dict[str, list[str]] = {
    "/": ["/a", "/b", "/data.json", "http://localhost:{port}/ext"],
    "/a": ["/a/1", "/b", "/"],
    "/b": ["/missing", "/private/secret"],
    "/ext": [],
    "/a/1": ["/a/1/deep"],
    "/private/secret": [],
    "/a/1/deep": [],
}


class Site:
    """Счётчики сервера: сколько раз запрошен каждый путь и пик одновременных запросов."""

    def __init__(self) -> None:
        self.hits: Counter[str] = Counter()
        self.active = 0
        self.max_active = 0
        self.delay = 0.0


def make_app(site: Site) -> web.Application:
    @web.middleware
    async def track(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        site.hits[request.path] += 1
        site.active += 1
        site.max_active = max(site.max_active, site.active)
        try:
            if site.delay:
                await asyncio.sleep(site.delay)
            return await handler(request)
        finally:
            site.active -= 1

    async def page(request: web.Request) -> web.Response:
        port = request.url.port
        hrefs = [href.format(port=port) for href in LINKS[request.path]]
        body = "".join(f'<a href="{h}">{h}</a>' for h in hrefs)
        return web.Response(
            text=f"<html><head><title>{request.path}</title></head><body>{body}</body></html>",
            content_type="text/html",
        )

    async def data(request: web.Request) -> web.Response:
        return web.json_response({"not": "html"})

    app = web.Application(middlewares=[track])
    app.add_routes([web.get(path, page) for path in LINKS])
    app.add_routes([web.get("/data.json", data)])  # /missing не объявлен → 404
    return app


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.fixture
async def server(aiohttp_server: AiohttpServer, site: Site) -> TestServer:
    return await aiohttp_server(make_app(site))


def url(server: TestServer, path: str) -> str:
    return str(server.make_url(path))


def paths(server: TestServer, urls: Iterable[str]) -> set[str]:
    """Множество путей, отбрасывая префикс http://127.0.0.1:<port>."""
    prefix = str(server.make_url("/")).rstrip("/")
    return {u.removeprefix(prefix) or "/" for u in urls}


def is_expected_failure(reason: str) -> bool:
    """Ошибка «от мира» (сеть, HTTP, тип контента), а не баг в нашем коде.

    Белый список, а не чёрный: новый тип бага (KeyError, AttributeError…) не
    проскочит только потому, что мы забыли внести его в список запрещённых.
    """
    if reason.startswith(("HTTP ", "not HTML: ")) or reason == "timeout":
        return True
    name = reason.split(":", 1)[0]
    exc_type = getattr(crawler.errors, name, None) or getattr(aiohttp, name, None)
    return isinstance(exc_type, type) and issubclass(exc_type, CrawlerError | aiohttp.ClientError)


def assert_crawl_state_is_consistent(crawler: AsyncCrawler) -> None:
    """Проверки после любого обхода.

    1. except Exception в воркере превращает баг в запись failed_urls — тест
       должен это заметить, а не пройти зелёным.
    2. Инвариант состояния. Выбран вариант «ослабленный инвариант без skipped»:
       URL, до которых не дошёл бюджет max_pages, остаются в очереди (queued).
       После обхода ничего не висит в работе, и каждый URL ровно в одном месте
       (заблокированные robots.txt — отдельное место).
    """
    bugs = {u: r for u, r in crawler.failed_urls.items() if not is_expected_failure(r)}
    assert not bugs, f"internal errors recorded as failures: {bugs}"

    p = crawler.progress()
    assert p.in_progress == 0
    assert p.processed + p.failed + p.blocked + p.queued == len(crawler.visited_urls)


@pytest.fixture(autouse=True)
def check_every_crawl(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Оборачивает AsyncCrawler.crawl: после каждого обхода в тестах — проверка состояния.

    Тест, который нарочно подсовывает баг, отключает её маркером allows_internal_errors.
    """
    if request.node.get_closest_marker("allows_internal_errors"):
        return
    original = AsyncCrawler.crawl

    async def checked(self: AsyncCrawler, *args: Any, **kwargs: Any) -> dict[str, ParsedPage]:
        result = await original(self, *args, **kwargs)
        assert_crawl_state_is_consistent(self)
        return result

    monkeypatch.setattr(AsyncCrawler, "crawl", checked)


async def crawl(server: TestServer, max_depth: int = 5, **kwargs: Any) -> AsyncCrawler:
    """Запускает обход и возвращает краулер, чтобы тест мог проверить его состояние."""
    crawler = AsyncCrawler(max_concurrent=4, max_depth=max_depth)
    async with crawler:
        await crawler.crawl([url(server, "/")], **kwargs)
    return crawler


# --- глубина ---


async def test_max_depth_zero_fetches_only_start_page(server: TestServer, site: Site) -> None:
    crawler = await crawl(server, max_depth=0)

    assert paths(server, crawler.processed_urls) == {"/"}
    assert set(site.hits) == {"/"}


async def test_max_depth_one(server: TestServer) -> None:
    crawler = await crawl(server, max_depth=1, same_domain_only=True)

    assert paths(server, crawler.processed_urls) == {"/", "/a", "/b"}
    assert paths(server, crawler.failed_urls) == {"/data.json"}
    # ссылки со страниц глубины 1 (уровень 2) в очередь не попали
    assert paths(server, crawler.visited_urls) == {"/", "/a", "/b", "/data.json"}


async def test_max_depth_two(server: TestServer) -> None:
    crawler = await crawl(server, max_depth=2, same_domain_only=True)

    assert paths(server, crawler.processed_urls) == {"/", "/a", "/b", "/a/1", "/private/secret"}
    assert "/a/1/deep" not in paths(server, crawler.visited_urls)


# --- дубликаты и ошибки ---


async def test_every_page_is_fetched_once(server: TestServer, site: Site) -> None:
    await crawl(server, same_domain_only=True)

    assert site.hits  # обход действительно что-то загрузил
    assert max(site.hits.values()) == 1, site.hits


async def test_failed_urls_contain_reason(server: TestServer) -> None:
    crawler = await crawl(server, same_domain_only=True)

    assert crawler.failed_urls[url(server, "/missing")] == "HTTP 404"
    assert crawler.failed_urls[url(server, "/data.json")].startswith("not HTML")


async def test_result_is_processed_pages(server: TestServer) -> None:
    async with AsyncCrawler(max_depth=1) as crawler:
        results = await crawler.crawl([url(server, "/")], same_domain_only=True)

    assert results == dict(crawler.processed_urls)
    assert results[url(server, "/a")]["title"] == "/a"


# --- фильтры ---


async def test_same_domain_only(server: TestServer) -> None:
    ext = f"http://localhost:{server.port}/ext"

    strict = await crawl(server, same_domain_only=True)
    assert ext not in strict.visited_urls

    loose = await crawl(server, same_domain_only=False)
    assert ext in loose.processed_urls


async def test_exclude_patterns(server: TestServer, site: Site) -> None:
    crawler = await crawl(
        server, same_domain_only=True, exclude_patterns=[r"/private/", r"\.json$"]
    )

    visited = paths(server, crawler.visited_urls)
    assert "/private/secret" not in visited
    assert "/data.json" not in visited
    assert "/private/secret" not in site.hits


async def test_include_patterns(server: TestServer) -> None:
    crawler = await crawl(server, same_domain_only=True, include_patterns=[r"/a(/|$)"])

    # стартовый URL не фильтруется, дальше — только ветка /a
    assert paths(server, crawler.visited_urls) == {"/", "/a", "/a/1", "/a/1/deep"}


# --- лимиты ---


@pytest.mark.parametrize("max_pages", [1, 3, 5])
async def test_max_pages_is_exact(server: TestServer, site: Site, max_pages: int) -> None:
    crawler = await crawl(server, same_domain_only=True, max_pages=max_pages)

    assert sum(site.hits.values()) == max_pages
    assert len(crawler.processed_urls) + len(crawler.failed_urls) == max_pages


async def test_urls_left_by_budget_stay_queued(server: TestServer) -> None:
    """Явная фиксация выбранного варианта: без skipped, остаток бюджета — это queued."""
    crawler = await crawl(server, same_domain_only=True, max_pages=2)

    p = crawler.progress()
    assert p.queued > 0  # бюджет кончился раньше, чем очередь
    assert p.processed + p.failed == 2
    assert p.processed + p.failed + p.queued == len(crawler.visited_urls)


async def test_full_crawl_leaves_nothing_queued(server: TestServer) -> None:
    crawler = await crawl(server, same_domain_only=True)

    assert crawler.progress().queued == 0
    assert len(crawler.processed_urls) + len(crawler.failed_urls) == len(crawler.visited_urls)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("HTTP 404", True),
        ("timeout", True),
        ("not HTML: application/json", True),
        ("ClientConnectorError: Cannot connect to host", True),
        ("NetworkError: ClientConnectorError: Cannot connect to host", True),
        ("CircuitOpenError: Circuit open for example.com", True),
        ("TypeError: bug in parser", False),
        ("NameError: name 'x' is not defined", False),
        ("KeyError: 'links'", False),
        ("ValueError: URL has no host", False),
    ],
)
def test_bug_detector(reason: str, expected: bool) -> None:
    """Сама проверка на баги тоже должна быть проверена."""
    assert is_expected_failure(reason) is expected


async def test_global_concurrency_is_limited(server: TestServer, site: Site) -> None:
    site.delay = 0.05
    async with AsyncCrawler(max_concurrent=2, max_depth=5) as crawler:
        await crawler.crawl([url(server, "/")], same_domain_only=True)

    assert site.max_active == 2


async def test_per_domain_concurrency_is_limited(server: TestServer, site: Site) -> None:
    site.delay = 0.05
    async with AsyncCrawler(max_concurrent=10, max_per_domain=1, max_depth=5) as crawler:
        await crawler.crawl([url(server, "/")], same_domain_only=True)

    assert site.max_active == 1


# --- прогресс и жизненный цикл ---


async def test_progress_is_reported(server: TestServer, site: Site) -> None:
    site.delay = 0.05
    reports: list[CrawlProgress] = []
    async with AsyncCrawler(max_concurrent=1, max_depth=5) as crawler:
        results = await crawler.crawl(
            [url(server, "/")],
            same_domain_only=True,
            on_progress=reports.append,
            progress_interval=0.05,
        )

    assert len(reports) >= 2  # промежуточные + финальный
    final = reports[-1]
    assert final.processed == len(results)
    assert final.failed == len(crawler.failed_urls)
    assert final.queued == final.in_progress == 0
    assert final.pages_per_sec > 0


async def test_on_page_reports_every_final_outcome(server: TestServer) -> None:
    events: list[PageEvent] = []
    crawler = await crawl(server, same_domain_only=True, on_page=events.append)

    by_path = {path: e for e in events for path in paths(server, [e.url])}
    assert len(by_path) == len(events)  # one event per page, retries are not events
    successes = {p for p, e in by_path.items() if e.outcome is PageOutcome.SUCCESS}
    failures = {p for p, e in by_path.items() if e.outcome is PageOutcome.FAILED}
    assert successes == paths(server, crawler.processed_urls)
    assert failures == paths(server, crawler.failed_urls) == {"/missing", "/data.json"}

    assert by_path["/"].status == 200
    assert by_path["/"].depth == 0
    assert by_path["/a/1"].depth == 2
    assert by_path["/missing"].status == 404
    assert by_path["/missing"].error_type == "PermanentError"
    assert by_path["/missing"].error == "HTTP 404"
    # not HTML is a failure, but the server did answer 200
    assert by_path["/data.json"].status == 200
    assert by_path["/data.json"].error_type == "UnsupportedContentTypeError"
    assert all(e.elapsed > 0 for e in events)


async def test_failing_on_page_does_not_stop_crawl(
    server: TestServer, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(event: PageEvent) -> None:
        raise RuntimeError("listener bug")

    reference = await crawl(server, same_domain_only=True)
    crawler = await crawl(server, same_domain_only=True, on_page=broken)

    assert crawler.processed_urls.keys() == reference.processed_urls.keys()
    assert "on_page callback failed" in caplog.text


async def test_crawler_stats_matches_crawl(server: TestServer) -> None:
    stats = CrawlerStats()
    stats.start()
    crawler = await crawl(server, on_page=stats.record)
    stats.finish()

    assert stats.successful == len(crawler.processed_urls)
    assert stats.failed == len(crawler.failed_urls)
    assert stats.total_pages == stats.successful + stats.failed
    assert stats.status_codes[404] == 1
    assert stats.status_codes[200] == stats.successful + 1  # + /data.json
    domains = dict(stats.top_domains())
    assert domains == {"127.0.0.1": stats.total_pages - 1, "localhost": 1}
    assert stats.duration > 0
    assert stats.pages_per_sec > 0


async def test_crawl_after_close_raises(server: TestServer) -> None:
    crawler = AsyncCrawler()
    await crawler.close()

    with pytest.raises(RuntimeError, match="closed"):
        await crawler.crawl([url(server, "/")])
    assert crawler.failed_urls == {}


async def test_invalid_start_urls_finish_immediately() -> None:
    async with AsyncCrawler() as crawler:
        results = await asyncio.wait_for(crawler.crawl(["mailto:x@y.z", "/relative"]), 1)

    assert results == {}
    assert crawler.visited_urls == set()


async def test_state_is_reset_between_crawls(server: TestServer) -> None:
    async with AsyncCrawler(max_depth=0) as crawler:
        await crawler.crawl([url(server, "/")])
        await crawler.crawl([url(server, "/a")])

        assert paths(server, crawler.visited_urls) == {"/a"}


def test_invalid_arguments() -> None:
    with pytest.raises(ValueError, match="max_depth"):
        AsyncCrawler(max_depth=-1)


async def test_invalid_max_pages() -> None:
    async with AsyncCrawler() as crawler:
        with pytest.raises(ValueError, match="max_pages"):
            await crawler.crawl(["https://a.com/"], max_pages=0)


# --- баги в нашем коде не вешают обход ---


class BuggyParser(HTMLParser):
    """Падает с TypeError на /b — имитация бага, а не сетевой ошибки."""

    async def parse_html(self, html: str, url: str) -> ParsedPage:
        if url.endswith("/b"):
            raise TypeError("bug in parser")
        return await super().parse_html(html, url)


@pytest.mark.allows_internal_errors
async def test_bug_while_processing_page_is_recorded_and_crawl_finishes(
    server: TestServer,
) -> None:
    async with AsyncCrawler(max_depth=5, parser=BuggyParser()) as crawler:
        results = await asyncio.wait_for(
            crawler.crawl([url(server, "/")], same_domain_only=True), 2
        )

    assert crawler.failed_urls[url(server, "/b")] == "TypeError: bug in parser"
    assert url(server, "/a/1/deep") in results  # остальной сайт обойдён
    # ссылки с упавшей страницы не добавлены — /b их так и не отдал
    assert url(server, "/private/secret") not in crawler.visited_urls


async def test_bug_after_mark_aborts_crawl_instead_of_hanging(
    server: TestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_filter(self: URLFilter, link: str) -> bool:
        raise ZeroDivisionError("bug in filter")

    monkeypatch.setattr(URLFilter, "__call__", broken_filter)

    async with AsyncCrawler(max_depth=5) as crawler:
        with pytest.raises(ExceptionGroup) as exc_info:
            await asyncio.wait_for(crawler.crawl([url(server, "/")]), 2)

    assert exc_info.group_contains(ZeroDivisionError, match="bug in filter")
