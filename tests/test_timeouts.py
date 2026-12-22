import asyncio
import math

import aiohttp
import pytest
from aiohttp import web
from pytest_aiohttp import AiohttpServer

from crawler.client import AsyncCrawler
from crawler.errors import NetworkError, RequestTimeoutError, TransientError
from crawler.retry import RetryPolicy, RetryStrategy
from crawler.timeouts import TimeoutEscalator, scale_timeout

URL = "https://example.com/"
BASE = aiohttp.ClientTimeout(total=10.0, connect=2.0, sock_read=4.0, sock_connect=1.0)


def test_scale_timeout_multiplies_every_set_field() -> None:
    scaled = scale_timeout(BASE, 1.5)

    assert scaled.total == 15.0
    assert scaled.connect == 3.0
    assert scaled.sock_read == 6.0
    assert scaled.sock_connect == 1.5


def test_scale_timeout_keeps_unset_fields_unset() -> None:
    scaled = scale_timeout(aiohttp.ClientTimeout(total=None, sock_read=2.0), 2.0)

    assert scaled.total is None
    assert scaled.connect is None
    assert scaled.sock_read == 4.0


def test_scale_timeout_keeps_ceil_threshold() -> None:
    base = aiohttp.ClientTimeout(total=1.0, ceil_threshold=9)

    assert scale_timeout(base, 3.0).ceil_threshold == 9


def test_scale_by_one_is_identity() -> None:
    assert scale_timeout(BASE, 1.0) == BASE


@pytest.mark.parametrize("factor", [0.5, 0.0, math.inf, math.nan])
def test_scale_timeout_rejects_bad_factor(factor: float) -> None:
    with pytest.raises(ValueError, match="factor"):
        scale_timeout(BASE, factor)


def make_escalator(factor: float = 2.0) -> TimeoutEscalator:
    return TimeoutEscalator(BASE, RetryPolicy(timeout_factor=factor))


def test_starts_with_base_timeout() -> None:
    escalator = make_escalator()

    assert escalator.current == BASE
    assert escalator.timeouts_seen == 0


def test_track_yields_current_timeout() -> None:
    escalator = make_escalator()

    with escalator.track() as timeout:
        assert timeout == BASE


@pytest.mark.parametrize("error", [RequestTimeoutError(URL, "Timeout"), TimeoutError()])
def test_timeout_grows_after_a_timeout(error: Exception) -> None:
    escalator = make_escalator(factor=2.0)

    with pytest.raises(type(error)), escalator.track():
        raise error

    assert escalator.timeouts_seen == 1
    assert escalator.current.total == 20.0
    assert escalator.current.sock_read == 8.0


def test_timeout_grows_exponentially() -> None:
    escalator = make_escalator(factor=2.0)
    seen: list[float | None] = []

    for _ in range(3):
        with pytest.raises(RequestTimeoutError), escalator.track() as timeout:
            seen.append(timeout.total)
            raise RequestTimeoutError(URL)

    assert seen == [10.0, 20.0, 40.0]


@pytest.mark.parametrize(
    "error",
    [
        NetworkError(URL, "refused"),
        TransientError(URL, "HTTP 503", status=503),
        ValueError("bug"),
    ],
)
def test_other_errors_do_not_grow_timeout(error: Exception) -> None:
    escalator = make_escalator()

    with pytest.raises(type(error)), escalator.track():
        raise error

    assert escalator.timeouts_seen == 0
    assert escalator.current == BASE


def test_cancellation_does_not_grow_timeout() -> None:
    escalator = make_escalator()

    with pytest.raises(asyncio.CancelledError), escalator.track():
        raise asyncio.CancelledError

    assert escalator.timeouts_seen == 0


def test_success_does_not_grow_timeout() -> None:
    escalator = make_escalator()

    with escalator.track():
        pass

    assert escalator.current == BASE


def test_factor_one_keeps_timeout() -> None:
    escalator = make_escalator(factor=1.0)

    with pytest.raises(RequestTimeoutError), escalator.track():
        raise RequestTimeoutError(URL)

    assert escalator.current == BASE


def test_strategy_default_timeout_factor_applies_to_timeouts() -> None:
    strategy = RetryStrategy()

    assert strategy.policy_for(RequestTimeoutError).timeout_factor == 1.5


SLOW_SECONDS = 0.3


def slow_app() -> web.Application:
    async def slow(request: web.Request) -> web.Response:
        await asyncio.sleep(SLOW_SECONDS)
        return web.Response(text="finally")

    app = web.Application()
    app.router.add_get("/slow", slow)
    return app


async def test_growing_timeout_lets_retry_succeed(aiohttp_server: AiohttpServer) -> None:
    server = await aiohttp_server(slow_app())
    url = str(server.make_url("/slow"))
    strategy = RetryStrategy(max_retries=2, base_delay=0.0, timeout_factor=2.0)
    escalator = TimeoutEscalator(
        aiohttp.ClientTimeout(total=0.2), strategy.policy_for(RequestTimeoutError)
    )
    used: list[float | None] = []

    async with aiohttp.ClientSession() as session:

        async def attempt() -> str:
            with escalator.track() as timeout:
                used.append(timeout.total)
                try:
                    async with session.get(url, timeout=timeout) as resp:
                        return await resp.text()
                except TimeoutError as e:
                    raise RequestTimeoutError(url, "Timeout") from e

        result = await strategy.execute_with_retry(attempt)

    assert result == "finally"
    assert used == [0.2, 0.4]
    assert escalator.timeouts_seen == 1


async def test_fetch_once_uses_request_timeout(aiohttp_server: AiohttpServer) -> None:
    server = await aiohttp_server(slow_app())
    url = str(server.make_url("/slow"))

    async with AsyncCrawler(total_timeout=5.0) as crawler:
        session = crawler._get_session()
        with pytest.raises(RequestTimeoutError):
            await crawler._fetch_once(
                session, url, "127.0.0.1", None, aiohttp.ClientTimeout(total=0.1)
            )
        result = await crawler._fetch_once(session, url, "127.0.0.1", None)

    assert result.text == "finally"
