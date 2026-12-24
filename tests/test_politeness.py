"""Интеграционные тесты дня 4: robots.txt, rate limiting, задержки, User-Agent, повторы.

Сайт:
    /                 → /private/secret, /a, /b
    /a                → /b
    /b
    /private/secret
    /flaky            первые site.failures запросов отвечают site.fail_status
    /robots.txt       site.robots (None → 404)
"""

import asyncio
import math
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, NamedTuple

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pytest_aiohttp import AiohttpServer

from crawler.client import AsyncCrawler, PageEvent, PageOutcome, RobotsDisallowedError
from crawler.errors import PermanentError, TransientError
from crawler.retry import RetryStrategy

LINKS: dict[str, list[str]] = {
    "/": ["/private/secret", "/a", "/b"],
    "/a": ["/b"],
    "/b": [],
    "/private/secret": [],
}

TOLERANCE = 0.01


class Hit(NamedTuple):
    path: str
    at: float
    user_agent: str


class Site:
    def __init__(self) -> None:
        self.hits: list[Hit] = []
        self.robots: str | None = "User-agent: *\nDisallow: /private\n"
        self.failures = 0
        self.fail_status = 503
        self.fail_headers: dict[str, str] = {}

    def count(self, path: str) -> int:
        return sum(1 for h in self.hits if h.path == path)

    def times(self, path: str | None = None) -> list[float]:
        return [h.at for h in self.hits if h.path != "/robots.txt" and path in (None, h.path)]


def make_app(site: Site) -> web.Application:
    @web.middleware
    async def track(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        site.hits.append(Hit(request.path, time.monotonic(), request.headers.get("User-Agent", "")))
        return await handler(request)

    async def page(request: web.Request) -> web.Response:
        body = "".join(f'<a href="{h}">{h}</a>' for h in LINKS[request.path])
        return web.Response(
            text=f"<html><head><title>{request.path}</title></head><body>{body}</body></html>",
            content_type="text/html",
        )

    async def robots(request: web.Request) -> web.Response:
        if site.robots is None:
            raise web.HTTPNotFound()
        return web.Response(text=site.robots)

    async def flaky(request: web.Request) -> web.Response:
        if site.failures > 0:
            site.failures -= 1
            return web.Response(status=site.fail_status, headers=site.fail_headers)
        return web.Response(text="finally ok")

    app = web.Application(middlewares=[track])
    app.add_routes([web.get(path, page) for path in LINKS])
    app.add_routes([web.get("/robots.txt", robots), web.get("/flaky", flaky)])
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
    prefix = str(server.make_url("/")).rstrip("/")
    return {u.removeprefix(prefix) or "/" for u in urls}


def gaps(times: list[float]) -> list[float]:
    return [b - a for a, b in zip(times, times[1:], strict=False)]


async def crawl(server: TestServer, max_pages: int = 100, **kwargs: Any) -> AsyncCrawler:
    kwargs.setdefault("max_concurrent", 4)
    async with AsyncCrawler(max_depth=5, **kwargs) as crawler:
        await crawler.crawl([url(server, "/")], max_pages=max_pages)
    return crawler


# --- robots.txt ---


async def test_disallowed_url_is_blocked_and_never_requested(
    server: TestServer, site: Site
) -> None:
    crawler = await crawl(server, respect_robots=True)

    assert paths(server, crawler.blocked_urls) == {"/private/secret"}
    assert paths(server, crawler.processed_urls) == {"/", "/a", "/b"}
    assert site.count("/private/secret") == 0
    assert not crawler.failed_urls  # блокировка — не ошибка
    assert crawler.progress().blocked == 1
    assert crawler.rate_stats.blocked_count == 1


async def test_blocked_url_is_reported_to_on_page(server: TestServer) -> None:
    events: list[PageEvent] = []
    async with AsyncCrawler(max_depth=5, respect_robots=True) as crawler:
        await crawler.crawl([url(server, "/")], on_page=events.append)

    blocked = [e for e in events if e.outcome is PageOutcome.BLOCKED]
    assert [e.url for e in blocked] == [url(server, "/private/secret")]
    assert blocked[0].status is None
    assert blocked[0].error is None


async def test_blocked_url_is_logged(server: TestServer, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO", logger="crawler.client"):
        await crawl(server, respect_robots=True)

    assert any(
        "Blocked by robots.txt" in r.message and "/private/secret" in r.message
        for r in caplog.records
    )


async def test_robots_is_ignored_when_disabled(server: TestServer, site: Site) -> None:
    crawler = await crawl(server, respect_robots=False)

    assert "/private/secret" in paths(server, crawler.processed_urls)
    assert site.count("/robots.txt") == 0


async def test_robots_txt_is_requested_once(server: TestServer, site: Site) -> None:
    await crawl(server, respect_robots=True)

    assert site.count("/robots.txt") == 1


async def test_missing_robots_txt_allows_everything(server: TestServer, site: Site) -> None:
    site.robots = None
    crawler = await crawl(server, respect_robots=True)

    assert "/private/secret" in paths(server, crawler.processed_urls)
    assert not crawler.blocked_urls


async def test_rules_for_own_user_agent_are_used(server: TestServer, site: Site) -> None:
    site.robots = "User-agent: *\nDisallow: /private\n\nUser-agent: MyBot\nDisallow: /a\n"
    crawler = await crawl(server, respect_robots=True, user_agent="MyBot/1.0")

    assert paths(server, crawler.blocked_urls) == {"/a"}
    assert "/private/secret" in paths(server, crawler.processed_urls)


async def test_blocked_urls_do_not_use_up_max_pages(server: TestServer) -> None:
    # бюджет 3: "/", затем /private/secret (заблокирован, бюджет возвращается), /a, /b
    crawler = await crawl(server, max_pages=3, respect_robots=True, max_concurrent=1)

    assert paths(server, crawler.processed_urls) == {"/", "/a", "/b"}


async def test_fetch_url_raises_for_disallowed_url(server: TestServer) -> None:
    async with AsyncCrawler(respect_robots=True) as crawler:
        with pytest.raises(RobotsDisallowedError):
            await crawler.fetch_url(url(server, "/private/secret"))
        assert await crawler.fetch_urls([url(server, "/private/secret")]) == {}


async def test_crawl_delay_from_robots_is_respected(server: TestServer, site: Site) -> None:
    site.robots = "User-agent: *\nCrawl-delay: 1\n"
    await crawl(server, max_pages=2, respect_robots=True)

    assert all(g >= 1 - TOLERANCE for g in gaps(site.times())), gaps(site.times())


# --- rate limiting и задержки ---


async def test_requests_per_second(server: TestServer, site: Site) -> None:
    await crawl(server, requests_per_second=10)

    times = site.times()
    assert len(times) == 4
    assert all(g >= 0.1 - TOLERANCE for g in gaps(times)), gaps(times)


async def test_min_delay(server: TestServer, site: Site) -> None:
    await crawl(server, min_delay=0.1)

    assert all(g >= 0.1 - TOLERANCE for g in gaps(site.times())), gaps(site.times())


async def test_jitter_makes_delays_irregular(server: TestServer, site: Site) -> None:
    await crawl(server, requests_per_second=20, jitter=0.05)

    page_gaps = gaps(site.times())
    assert all(0.05 - TOLERANCE <= g <= 0.1 + 0.05 for g in page_gaps), page_gaps


async def test_global_rate_limit(server: TestServer, site: Site) -> None:
    await crawl(server, requests_per_second=10, per_domain_rate=False)

    assert all(g >= 0.1 - TOLERANCE for g in gaps(site.times())), gaps(site.times())


async def test_no_limits_by_default(server: TestServer, site: Site) -> None:
    start = time.monotonic()
    crawler = await crawl(server)

    assert time.monotonic() - start < 0.5
    assert site.count("/robots.txt") == 0
    assert "/private/secret" in paths(server, crawler.processed_urls)


async def test_spec_example_configuration(server: TestServer, site: Site) -> None:
    crawler = AsyncCrawler(
        max_concurrent=5,
        requests_per_second=2.0,
        respect_robots=True,
        min_delay=0.5,
        user_agent="MyBot/1.0",
    )
    async with crawler:
        await crawler.crawl([url(server, "/")], max_pages=2)

    assert all(g >= 0.5 - TOLERANCE for g in gaps(site.times()))
    assert {h.user_agent for h in site.hits} == {"MyBot/1.0"}


# --- статистика ---


async def test_progress_contains_rate_statistics(server: TestServer) -> None:
    crawler = await crawl(server, requests_per_second=20, respect_robots=True)

    p = crawler.progress()
    stats = crawler.rate_stats
    assert stats.total_requests == 3  # robots.txt не считается, /private заблокирован
    assert stats.avg_interval >= 0.05 - TOLERANCE
    assert 0 < stats.requests_per_sec <= 20 + 1
    assert p.blocked == 1
    assert p.avg_interval == stats.avg_interval


# --- User-Agent ---


async def test_user_agent_is_sent(server: TestServer, site: Site) -> None:
    await crawl(server, respect_robots=True, user_agent="MyBot/1.0")

    assert {h.user_agent for h in site.hits} == {"MyBot/1.0"}


async def test_user_agents_rotate(server: TestServer, site: Site) -> None:
    async with AsyncCrawler(user_agent=["A/1", "B/1"]) as crawler:
        for _ in range(4):
            await crawler.fetch_url(url(server, "/b"))

    assert [h.user_agent for h in site.hits] == ["A/1", "B/1", "A/1", "B/1"]


async def test_robots_rules_use_primary_user_agent(server: TestServer, site: Site) -> None:
    site.robots = "User-agent: B\nDisallow: /\n\nUser-agent: A\nDisallow: /a\n"
    crawler = await crawl(server, respect_robots=True, user_agent=["A/1", "B/1"])

    assert paths(server, crawler.blocked_urls) == {"/a"}  # правила A, хотя запросы шлёт и B
    assert Counter(h.user_agent for h in site.hits if h.path != "/robots.txt") == {
        "A/1": 2,
        "B/1": 1,
    }


# --- повторы с экспоненциальным backoff ---


async def test_retry_until_success(server: TestServer, site: Site) -> None:
    site.failures = 2
    async with AsyncCrawler(
        retry_strategy=RetryStrategy(max_retries=2, base_delay=0.01)
    ) as crawler:
        assert await crawler.fetch_url(url(server, "/flaky")) == "finally ok"

    assert site.count("/flaky") == 3


async def test_gives_up_after_max_retries(server: TestServer, site: Site) -> None:
    site.failures = 10
    async with AsyncCrawler(
        retry_strategy=RetryStrategy(max_retries=2, base_delay=0.01)
    ) as crawler:
        with pytest.raises(TransientError) as exc_info:
            await crawler.fetch_url(url(server, "/flaky"))

    assert exc_info.value.status == 503
    assert site.count("/flaky") == 3


async def test_no_retries_by_default(server: TestServer, site: Site) -> None:
    site.failures = 1
    async with AsyncCrawler() as crawler:
        with pytest.raises(TransientError):
            await crawler.fetch_url(url(server, "/flaky"))

    assert site.count("/flaky") == 1


@pytest.mark.parametrize("status", [400, 403, 404])
async def test_client_errors_are_not_retried(server: TestServer, site: Site, status: int) -> None:
    site.failures, site.fail_status = 1, status
    async with AsyncCrawler(
        retry_strategy=RetryStrategy(max_retries=3, base_delay=0.01)
    ) as crawler:
        with pytest.raises(PermanentError):
            await crawler.fetch_url(url(server, "/flaky"))

    assert site.count("/flaky") == 1


async def test_backoff_grows_exponentially(server: TestServer, site: Site) -> None:
    site.failures = 3
    async with AsyncCrawler(
        retry_strategy=RetryStrategy(max_retries=3, base_delay=0.05)
    ) as crawler:
        await crawler.fetch_url(url(server, "/flaky"))

    expected = [0.05, 0.1, 0.2]
    actual = gaps(site.times("/flaky"))
    assert all(a >= e - TOLERANCE for a, e in zip(actual, expected, strict=True)), actual


async def test_retry_after_header_is_honoured(server: TestServer, site: Site) -> None:
    site.failures, site.fail_status = 1, 429
    site.fail_headers = {"Retry-After": "0.3"}
    async with AsyncCrawler(
        retry_strategy=RetryStrategy(max_retries=1, base_delay=0.01)
    ) as crawler:
        await crawler.fetch_url(url(server, "/flaky"))

    assert gaps(site.times("/flaky"))[0] >= 0.3 - TOLERANCE


async def test_retry_after_is_capped(server: TestServer, site: Site) -> None:
    site.failures, site.fail_status = 1, 429
    site.fail_headers = {"Retry-After": "3600"}
    start = time.monotonic()
    async with AsyncCrawler(
        retry_strategy=RetryStrategy(max_retries=1, base_delay=0.01, max_delay=0.1)
    ) as crawler:
        await crawler.fetch_url(url(server, "/flaky"))

    assert time.monotonic() - start < 1


async def test_timeout_is_retried(aiohttp_server: AiohttpServer) -> None:
    calls = 0

    async def slow_once(request: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(1)
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", slow_once)
    server = await aiohttp_server(app)

    async with AsyncCrawler(
        read_timeout=0.1, retry_strategy=RetryStrategy(max_retries=1, base_delay=0.01)
    ) as crawler:
        assert await crawler.fetch_url(url(server, "/")) == "ok"
    assert calls == 2


async def test_failed_page_in_crawl_is_retried(server: TestServer, site: Site) -> None:
    site.failures = 1
    async with AsyncCrawler(
        max_depth=0, retry_strategy=RetryStrategy(max_retries=1, base_delay=0.01)
    ) as crawler:
        results = await crawler.crawl([url(server, "/flaky")])

    # /flaky отдаёт text/plain: после успешного повтора это «не HTML», а не HTTP 503
    assert results == {}
    assert crawler.failed_urls[url(server, "/flaky")].startswith("not HTML")


# --- валидация ---


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"requests_per_second": 0}, "requests_per_second"),
        ({"requests_per_second": math.nan}, "requests_per_second"),
        ({"min_delay": -1}, "min_delay"),
        ({"jitter": math.inf}, "jitter"),
        ({"user_agent": ""}, "User-Agent"),
        ({"user_agent": "Bot\r\nX: 1"}, "control characters"),
    ],
)
def test_invalid_politeness_arguments(kwargs: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        AsyncCrawler(**kwargs)
