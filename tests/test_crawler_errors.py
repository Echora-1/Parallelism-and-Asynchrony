import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pytest_aiohttp import AiohttpServer

from crawler.circuit_breaker import CircuitBreaker
from crawler.client import AsyncCrawler
from crawler.errors import CircuitOpenError, PermanentError, RequestTimeoutError, TransientError
from crawler.retry import RetryStrategy


def fast(max_retries: int, **kwargs: Any) -> RetryStrategy:
    return RetryStrategy(max_retries=max_retries, base_delay=0.01, max_delay=0.05, **kwargs)


type Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


class Site:
    def __init__(self) -> None:
        self.hits: Counter[str] = Counter()
        self.flaky_failures = 1
        self.slow_delays = [0.3]


def make_app(site: Site) -> web.Application:
    @web.middleware
    async def count(request: web.Request, handler: Handler) -> web.StreamResponse:
        site.hits[request.path] += 1
        return await handler(request)

    def html(body: str) -> web.Response:
        return web.Response(text=f"<html><body>{body}</body></html>", content_type="text/html")

    async def index(request: web.Request) -> web.Response:
        links = "".join(f'<a href="{p}">{p}</a>' for p in ("/flaky", "/missing", "/broken"))
        return html(links)

    async def flaky(request: web.Request) -> web.Response:
        if site.flaky_failures > 0:
            site.flaky_failures -= 1
            return web.Response(status=503)
        return html("recovered")

    async def missing(request: web.Request) -> web.Response:
        return web.Response(status=404)

    async def forbidden(request: web.Request) -> web.Response:
        return web.Response(status=403)

    async def broken(request: web.Request) -> web.Response:
        return web.Response(status=500)

    async def down(request: web.Request) -> web.Response:
        return web.Response(status=503)

    async def slow(request: web.Request) -> web.Response:
        if site.slow_delays:
            await asyncio.sleep(site.slow_delays.pop(0))
        return html("slow but fine")

    app = web.Application(middlewares=[count])
    app.add_routes(
        [
            web.get("/", index),
            web.get("/flaky", flaky),
            web.get("/missing", missing),
            web.get("/forbidden", forbidden),
            web.get("/broken", broken),
            web.get("/down/{n}", down),
            web.get("/slow", slow),
        ]
    )
    return app


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.fixture
async def server(aiohttp_server: AiohttpServer, site: Site) -> TestServer:
    return await aiohttp_server(make_app(site))


def url(server: TestServer, path: str) -> str:
    return str(server.make_url(path))


async def test_crawl_retries_transient_errors_and_records_stats(
    server: TestServer, site: Site
) -> None:
    strategy = fast(2)
    async with AsyncCrawler(max_depth=1, retry_strategy=strategy) as crawler:
        results = await crawler.crawl([url(server, "/")])

    assert url(server, "/flaky") in results
    assert site.hits["/flaky"] == 2
    assert site.hits["/missing"] == 1
    assert site.hits["/broken"] == 2  # ServerError: one retry by default

    stats = crawler.error_stats
    assert stats.errors_by_type == {"TransientError": 1, "PermanentError": 1, "ServerError": 2}
    assert stats.retries == 2
    assert stats.successful_retries == 1
    assert stats.permanent_failures == [url(server, "/missing")]
    assert set(stats.failures) == {url(server, "/missing"), url(server, "/broken")}
    assert crawler.failed_urls[url(server, "/missing")] == "HTTP 404"
    assert crawler.failed_urls[url(server, "/broken")] == "HTTP 500"


@pytest.mark.parametrize("path", ["/missing", "/forbidden"])
async def test_permanent_errors_are_not_retried(server: TestServer, site: Site, path: str) -> None:
    strategy = fast(3)
    async with AsyncCrawler(retry_strategy=strategy) as crawler:
        with pytest.raises(PermanentError):
            await crawler.fetch_url(url(server, path))

    assert site.hits[path] == 1
    assert crawler.error_stats.retries == 0
    assert crawler.error_stats.permanent_failures == [url(server, path)]


async def test_timeout_grows_on_retry(server: TestServer, site: Site) -> None:
    site.slow_delays = [0.3, 0.15]
    async with AsyncCrawler(
        read_timeout=0.1, retry_strategy=fast(1, timeout_factor=1.0)
    ) as crawler:
        with pytest.raises(RequestTimeoutError):
            await crawler.fetch_url(url(server, "/slow"))

    site.slow_delays = [0.3, 0.15]
    async with AsyncCrawler(
        read_timeout=0.1, retry_strategy=fast(1, timeout_factor=2.0)
    ) as crawler:
        assert "slow but fine" in await crawler.fetch_url(url(server, "/slow"))

    assert site.hits["/slow"] == 4
    assert crawler.error_stats.errors_by_type == {"RequestTimeoutError": 1}
    assert crawler.error_stats.successful_retries == 1


async def test_error_stats_are_reset_for_each_crawl(server: TestServer, site: Site) -> None:
    async with AsyncCrawler(max_depth=0) as crawler:
        await crawler.crawl([url(server, "/missing")])
        assert crawler.error_stats.total_errors == 1

        await crawler.crawl([url(server, "/")])
        assert crawler.error_stats.total_errors == 0


async def test_circuit_breaker_stops_requests_to_a_failing_domain(
    server: TestServer, site: Site
) -> None:
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout=60)
    urls = [url(server, f"/down/{n}") for n in range(5)]

    async with AsyncCrawler(max_concurrent=1, circuit_breaker=breaker) as crawler:
        assert await crawler.fetch_urls(urls) == {}

    assert sum(site.hits.values()) == 2
    assert crawler.error_stats.errors_by_type == {"TransientError": 2, "CircuitOpenError": 3}
    assert crawler.error_stats.permanent_failures == []


async def test_open_circuit_marks_crawl_pages_as_failed(server: TestServer, site: Site) -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=60)
    async with AsyncCrawler(max_concurrent=1, circuit_breaker=breaker) as crawler:
        with pytest.raises(TransientError):
            await crawler.fetch_url(url(server, "/down/0"))
        await crawler.crawl([url(server, "/")])

    assert site.hits["/"] == 0
    assert crawler.failed_urls[url(server, "/")].startswith("CircuitOpenError: Circuit open")


async def test_circuit_open_error_is_raised_by_fetch_url(server: TestServer) -> None:
    breaker = CircuitBreaker(failure_threshold=1, recovery_timeout=60)
    async with AsyncCrawler(circuit_breaker=breaker) as crawler:
        with pytest.raises(TransientError):
            await crawler.fetch_url(url(server, "/down/0"))
        with pytest.raises(CircuitOpenError) as info:
            await crawler.fetch_url(url(server, "/flaky"))

    assert info.value.domain == "127.0.0.1"
    assert info.value.retry_after is not None
    assert 0 < info.value.retry_after <= 60


async def test_retry_attempts_and_outcome_are_logged(
    server: TestServer, caplog: pytest.LogCaptureFixture
) -> None:
    strategy = RetryStrategy(max_retries=2, base_delay=0.01, policies={})
    async with AsyncCrawler(retry_strategy=strategy) as crawler:
        with caplog.at_level(logging.INFO, logger="crawler.client"):
            await crawler.fetch_url(url(server, "/flaky"))
            with pytest.raises(PermanentError):
                await crawler.fetch_url(url(server, "/missing"))
            with pytest.raises(TransientError):
                await crawler.fetch_url(url(server, "/down/1"))

    flaky, missing, down = url(server, "/flaky"), url(server, "/missing"), url(server, "/down/1")
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert f"Retry 1/2 for {flaky} in 0.01s after TransientError: HTTP 503 Service Unavailable" in (
        messages
    )
    assert any(m.startswith(f"Fetched {flaky} after 2 attempts (") for m in messages)
    assert (
        f"Failed {missing} after 1 attempt(s), not retryable: PermanentError: HTTP 404 Not Found"
        in messages
    )
    assert (
        f"Gave up on {down} after 3 attempt(s): TransientError: HTTP 503 Service Unavailable"
        in messages
    )
    gave_up = next(r for r in caplog.records if r.getMessage().startswith("Gave up"))
    assert gave_up.levelno == logging.ERROR


async def test_default_crawler_does_not_retry(server: TestServer, site: Site) -> None:
    async with AsyncCrawler() as crawler:
        with pytest.raises(TransientError):
            await crawler.fetch_url(url(server, "/flaky"))

    assert site.hits["/flaky"] == 1
