import asyncio
from collections.abc import AsyncIterator

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pytest_aiohttp import AiohttpServer

from crawler.robots import RobotsParser, RobotsRules

ROBOTS = """\
User-agent: *
Disallow: /private
Crawl-delay: 2

User-agent: MyBot
Disallow: /mybot-only
"""


# --- RobotsRules: разбор текста без сети ---


def test_disallow_blocks_matching_paths() -> None:
    rules = RobotsRules.from_text(ROBOTS)

    assert not rules.can_fetch("https://a.com/private")
    assert not rules.can_fetch("https://a.com/private/deep/page")
    assert rules.can_fetch("https://a.com/public")


def test_specific_group_replaces_star_group() -> None:
    rules = RobotsRules.from_text(ROBOTS)

    assert not rules.can_fetch("https://a.com/mybot-only", "MyBot/1.0")
    # правила * к MyBot не применяются: у него своя группа
    assert rules.can_fetch("https://a.com/private", "MyBot/1.0")
    assert rules.can_fetch("https://a.com/mybot-only", "OtherBot/2.0")


def test_crawl_delay_per_group() -> None:
    rules = RobotsRules.from_text(ROBOTS)

    assert rules.crawl_delay() == 2.0
    assert rules.crawl_delay("OtherBot/2.0") == 2.0
    assert rules.crawl_delay("MyBot/1.0") is None  # в группе MyBot задержки нет


def test_fractional_crawl_delay_is_ignored() -> None:
    """Известное ограничение urllib.robotparser, описано в README."""
    rules = RobotsRules.from_text("User-agent: *\nCrawl-delay: 2.5\n")
    assert rules.crawl_delay() is None


@pytest.mark.parametrize("text", ["", "# only a comment\n", "User-agent: *\n"])
def test_empty_rules_allow_everything(text: str) -> None:
    rules = RobotsRules.from_text(text)

    assert rules.can_fetch("https://a.com/anything")
    assert rules.crawl_delay() is None


def test_allow_all() -> None:
    rules = RobotsRules.allow_all()

    assert rules.can_fetch("https://a.com/private", "MyBot/1.0")
    assert rules.crawl_delay() is None


# --- RobotsParser: загрузка и кэш ---


class RobotsSite:
    def __init__(self) -> None:
        self.hits = 0
        self.status = 200
        self.body: bytes = ROBOTS.encode()
        self.delay = 0.0


@pytest.fixture
def site() -> RobotsSite:
    return RobotsSite()


@pytest.fixture
async def server(aiohttp_server: AiohttpServer, site: RobotsSite) -> TestServer:
    async def robots(request: web.Request) -> web.Response:
        site.hits += 1
        if site.delay:
            await asyncio.sleep(site.delay)
        return web.Response(
            status=site.status, body=site.body, content_type="text/plain", charset="utf-8"
        )

    app = web.Application()
    app.router.add_get("/robots.txt", robots)
    return await aiohttp_server(app)


@pytest.fixture
async def parser() -> AsyncIterator[RobotsParser]:
    async with aiohttp.ClientSession() as session:
        robots = RobotsParser(session, user_agent="MyBot/1.0")
        yield robots
        await robots.close()


def url(server: TestServer, path: str = "/") -> str:
    return str(server.make_url(path))


async def test_fetch_and_check_rules(server: TestServer, parser: RobotsParser) -> None:
    await parser.fetch_robots(url(server))

    assert not parser.can_fetch(url(server, "/mybot-only"))  # user_agent по умолчанию — MyBot
    assert parser.can_fetch(url(server, "/private"))
    assert not parser.can_fetch(url(server, "/private"), "*")
    assert parser.get_crawl_delay(url(server), "*") == 2.0
    assert parser.get_crawl_delay(url(server)) is None


async def test_rules_are_cached_per_origin(
    server: TestServer, parser: RobotsParser, site: RobotsSite
) -> None:
    for path in ("/", "/a", "/b/c?x=1"):
        await parser.fetch_robots(url(server, path))

    assert site.hits == 1


async def test_concurrent_fetches_share_one_request(
    server: TestServer, parser: RobotsParser, site: RobotsSite
) -> None:
    site.delay = 0.05
    results = await asyncio.gather(*(parser.fetch_robots(url(server)) for _ in range(10)))

    assert site.hits == 1
    assert all(r is results[0] for r in results)


async def test_different_origins_are_cached_separately(
    server: TestServer, parser: RobotsParser, site: RobotsSite
) -> None:
    await parser.fetch_robots(f"http://127.0.0.1:{server.port}/")
    await parser.fetch_robots(f"http://localhost:{server.port}/")

    assert site.hits == 2


async def test_host_case_does_not_matter(
    server: TestServer, parser: RobotsParser, site: RobotsSite
) -> None:
    await parser.fetch_robots(f"http://LOCALHOST:{server.port}/")
    await parser.fetch_robots(f"http://localhost:{server.port}/")

    assert site.hits == 1


@pytest.mark.parametrize("status", [404, 403, 500, 503])
async def test_error_status_allows_everything(
    server: TestServer, parser: RobotsParser, site: RobotsSite, status: int
) -> None:
    site.status = status
    rules = await parser.fetch_robots(url(server))

    assert rules.can_fetch(url(server, "/private"), "*")
    assert rules.crawl_delay("*") is None


async def test_unreachable_host_allows_everything(
    parser: RobotsParser, unused_tcp_port: int
) -> None:
    rules = await parser.fetch_robots(f"http://127.0.0.1:{unused_tcp_port}/")
    assert rules.can_fetch(f"http://127.0.0.1:{unused_tcp_port}/private")


async def test_broken_encoding_does_not_fail(
    server: TestServer, parser: RobotsParser, site: RobotsSite
) -> None:
    site.body = b"User-agent: *\nDisallow: /private\n# \xff\xfe broken\n"
    rules = await parser.fetch_robots(url(server))

    assert not rules.can_fetch(url(server, "/private"), "*")


async def test_can_fetch_before_loading_raises(server: TestServer, parser: RobotsParser) -> None:
    with pytest.raises(RuntimeError, match="not loaded"):
        parser.can_fetch(url(server, "/private"))
    with pytest.raises(RuntimeError, match="not loaded"):
        parser.get_crawl_delay(url(server))


async def test_is_allowed_loads_rules_on_demand(
    server: TestServer, parser: RobotsParser, site: RobotsSite
) -> None:
    assert not await parser.is_allowed(url(server, "/mybot-only"))
    assert await parser.is_allowed(url(server, "/private"))
    assert site.hits == 1


async def test_cancelled_waiter_does_not_cancel_shared_download(
    server: TestServer, parser: RobotsParser, site: RobotsSite
) -> None:
    site.delay = 0.1
    first = asyncio.create_task(parser.fetch_robots(url(server)))
    second = asyncio.create_task(parser.fetch_robots(url(server)))
    await asyncio.sleep(0.02)

    first.cancel()
    rules = await second

    assert not rules.can_fetch(url(server, "/private"), "*")
    assert site.hits == 1
    with pytest.raises(asyncio.CancelledError):
        await first


async def test_close_cancels_pending_downloads(
    server: TestServer, parser: RobotsParser, site: RobotsSite
) -> None:
    site.delay = 5
    pending = asyncio.create_task(parser.fetch_robots(url(server)))
    await asyncio.sleep(0.02)

    await asyncio.wait_for(parser.close(), 1)

    with pytest.raises(asyncio.CancelledError):
        await pending


async def test_url_without_host_is_rejected(parser: RobotsParser) -> None:
    with pytest.raises(ValueError, match="no host"):
        await parser.fetch_robots("http:///path")


@pytest.mark.parametrize("bad_timeout", [0.0, -1.0, float("nan")])
async def test_invalid_timeout(bad_timeout: float) -> None:
    async with aiohttp.ClientSession() as session:
        with pytest.raises(ValueError, match="timeout"):
            RobotsParser(session, timeout=bad_timeout)
