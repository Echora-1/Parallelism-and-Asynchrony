import asyncio
import gzip
import logging
from collections import Counter
from collections.abc import AsyncIterator, Callable

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from pytest_aiohttp import AiohttpServer

from crawler.sitemap import SitemapError, SitemapParser

NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


def urlset(*locs: str, ns: str = NS) -> bytes:
    body = "".join(f"<url><loc>{loc}</loc><lastmod>2026-12-01</lastmod></url>" for loc in locs)
    return f'<?xml version="1.0" encoding="UTF-8"?><urlset {ns}>{body}</urlset>'.encode()


def index(*locs: str) -> bytes:
    body = "".join(f"<sitemap><loc>{loc}</loc></sitemap>" for loc in locs)
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><sitemapindex {NS}>{body}</sitemapindex>'.encode()
    )


class Site:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.hits: Counter[str] = Counter()
        self.delay = 0.0
        self.active = 0
        self.max_active = 0


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.fixture
async def server(aiohttp_server: AiohttpServer, site: Site) -> TestServer:
    async def handler(request: web.Request) -> web.Response:
        site.hits[request.path] += 1
        site.active += 1
        site.max_active = max(site.max_active, site.active)
        try:
            if site.delay:
                await asyncio.sleep(site.delay)
            if request.path not in site.files:
                raise web.HTTPNotFound()
            return web.Response(body=site.files[request.path], content_type="application/xml")
        finally:
            site.active -= 1

    app = web.Application()
    app.router.add_get("/{tail:.*}", handler)
    return await aiohttp_server(app)


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
        yield s


@pytest.fixture
def at(server: TestServer) -> Callable[[str], str]:
    return lambda path: str(server.make_url(path))


async def test_plain_urlset(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    site.files["/sitemap.xml"] = urlset("https://a.com/", "https://a.com/b", "https://a.com/c")

    urls = await SitemapParser(session).fetch_sitemap(at("/sitemap.xml"))

    assert urls == ["https://a.com/", "https://a.com/b", "https://a.com/c"]


async def test_urlset_without_namespace(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    site.files["/s.xml"] = urlset("https://a.com/x", ns="")

    assert await SitemapParser(session).fetch_sitemap(at("/s.xml")) == ["https://a.com/x"]


async def test_index_is_followed_recursively_in_document_order(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    site.delay = 0.01
    site.files["/index.xml"] = index(at("/nested.xml"), at("/b.xml"))
    site.files["/nested.xml"] = index(at("/a1.xml"), at("/a2.xml"))
    site.files["/a1.xml"] = urlset("https://a.com/1")
    site.files["/a2.xml"] = urlset("https://a.com/2")
    site.files["/b.xml"] = urlset("https://b.org/1")

    urls = await SitemapParser(session).fetch_sitemap(at("/index.xml"))

    # b.xml answers before nested.xml's children, yet the order follows the files
    assert urls == ["https://a.com/1", "https://a.com/2", "https://b.org/1"]


async def test_duplicates_are_removed(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    site.files["/index.xml"] = index(at("/a.xml"), at("/b.xml"))
    site.files["/a.xml"] = urlset("https://a.com/1", "https://a.com/2")
    site.files["/b.xml"] = urlset("https://a.com/2", "https://a.com/3", "https://a.com/1")

    urls = await SitemapParser(session).fetch_sitemap(at("/index.xml"))

    assert urls == ["https://a.com/1", "https://a.com/2", "https://a.com/3"]


async def test_invalid_and_relative_locs(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    site.files["/s.xml"] = urlset("mailto:x@y.z", "/relative", "  https://a.com/ok  ", "")

    urls = await SitemapParser(session).fetch_sitemap(at("/s.xml"))

    assert urls == [at("/relative"), "https://a.com/ok"]


async def test_gzipped_sitemap(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    site.files["/sitemap.xml.gz"] = gzip.compress(urlset("https://a.com/gz"))

    assert await SitemapParser(session).fetch_sitemap(at("/sitemap.xml.gz")) == ["https://a.com/gz"]


async def test_cycle_between_indexes_is_fetched_once(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    site.files["/a.xml"] = index(at("/b.xml"), at("/pages.xml"))
    site.files["/b.xml"] = index(at("/a.xml"), at("/pages.xml"))
    site.files["/pages.xml"] = urlset("https://a.com/1")

    urls = await SitemapParser(session).fetch_sitemap(at("/a.xml"))

    assert urls == ["https://a.com/1"]
    assert site.hits == {"/a.xml": 1, "/b.xml": 1, "/pages.xml": 1}


async def test_max_depth_stops_recursion(
    session: aiohttp.ClientSession,
    site: Site,
    at: Callable[[str], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    site.files["/0.xml"] = index(at("/1.xml"), at("/top.xml"))
    site.files["/1.xml"] = index(at("/deep.xml"))
    site.files["/top.xml"] = urlset("https://a.com/top")
    site.files["/deep.xml"] = urlset("https://a.com/deep")

    urls = await SitemapParser(session, max_depth=1).fetch_sitemap(at("/0.xml"))

    assert urls == ["https://a.com/top"]
    assert "/deep.xml" not in site.hits
    assert "max_depth=1 reached" in caplog.text


async def test_max_urls_caps_the_result(
    session: aiohttp.ClientSession,
    site: Site,
    at: Callable[[str], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    site.files["/index.xml"] = index(at("/a.xml"), at("/b.xml"))
    site.files["/a.xml"] = urlset(*(f"https://a.com/{i}" for i in range(3)))
    site.files["/b.xml"] = urlset(*(f"https://b.org/{i}" for i in range(3)))

    urls = await SitemapParser(session, max_urls=4).fetch_sitemap(at("/index.xml"))

    assert urls == ["https://a.com/0", "https://a.com/1", "https://a.com/2", "https://b.org/0"]
    assert "stopped at max_urls=4" in caplog.text


async def test_broken_child_is_skipped(
    session: aiohttp.ClientSession,
    site: Site,
    at: Callable[[str], str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    site.files["/index.xml"] = index(at("/missing.xml"), at("/bad.xml"), at("/ok.xml"))
    site.files["/bad.xml"] = b"<urlset><url><loc>broken"
    site.files["/ok.xml"] = urlset("https://a.com/ok")

    with caplog.at_level(logging.WARNING):
        urls = await SitemapParser(session).fetch_sitemap(at("/index.xml"))

    assert urls == ["https://a.com/ok"]
    assert "HTTP 404" in caplog.text
    assert "Invalid XML" in caplog.text


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (None, "HTTP 404"),
        (b"not xml at all", "Invalid XML"),
        (b"<html><body>hi</body></html>", r"Not a sitemap \(root element <html>\)"),
        (b"\x1f\x8b\x08garbage", "Corrupt gzip"),
    ],
)
async def test_top_level_failure_raises(
    session: aiohttp.ClientSession,
    site: Site,
    at: Callable[[str], str],
    body: bytes | None,
    message: str,
) -> None:
    if body is not None:
        site.files["/s.xml"] = body

    with pytest.raises(SitemapError, match=message):
        await SitemapParser(session).fetch_sitemap(at("/s.xml"))


async def test_unreachable_host_raises(session: aiohttp.ClientSession) -> None:
    with pytest.raises(SitemapError, match="Download failed"):
        await SitemapParser(session).fetch_sitemap("http://127.0.0.1:1/sitemap.xml")


async def test_invalid_sitemap_url(session: aiohttp.ClientSession) -> None:
    with pytest.raises(SitemapError, match="Not an absolute"):
        await SitemapParser(session).fetch_sitemap("/sitemap.xml")


async def test_oversized_sitemap_is_rejected(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    site.files["/s.xml"] = urlset(*(f"https://a.com/{i}" for i in range(100)))

    with pytest.raises(SitemapError, match="Larger than 1000 bytes"):
        await SitemapParser(session, max_bytes=1000).fetch_sitemap(at("/s.xml"))


async def test_gzip_bomb_is_rejected(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    bomb = gzip.compress(b"<urlset>" + b" " * 10_000_000 + b"</urlset>")
    site.files["/bomb.xml.gz"] = bomb
    assert len(bomb) < 20_000

    with pytest.raises(SitemapError, match="once decompressed"):
        await SitemapParser(session, max_bytes=1_000_000).fetch_sitemap(at("/bomb.xml.gz"))


async def test_entity_expansion_bomb_is_rejected(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    entities = '<!ENTITY a "aaaaaaaaaa">' + "".join(
        f'<!ENTITY {chr(98 + i)} "{("&" + chr(97 + i) + ";") * 10}">' for i in range(9)
    )
    site.files["/s.xml"] = (
        f'<?xml version="1.0"?><!DOCTYPE l [{entities}]><urlset>&j;</urlset>'.encode()
    )

    with pytest.raises(SitemapError, match="Invalid XML"):
        await SitemapParser(session).fetch_sitemap(at("/s.xml"))


async def test_child_downloads_are_concurrent_but_limited(
    session: aiohttp.ClientSession, site: Site, at: Callable[[str], str]
) -> None:
    site.delay = 0.05
    children = [f"/c{i}.xml" for i in range(8)]
    site.files["/index.xml"] = index(*(at(c) for c in children))
    for i, child in enumerate(children):
        site.files[child] = urlset(f"https://a.com/{i}")

    urls = await SitemapParser(session, concurrency=3).fetch_sitemap(at("/index.xml"))

    assert len(urls) == 8
    assert site.max_active == 3


def test_invalid_arguments() -> None:
    session = object.__new__(aiohttp.ClientSession)  # never used: validation comes first
    for kwargs in ({"max_depth": -1}, {"max_urls": 0}, {"max_bytes": 0}, {"concurrency": 0}):
        with pytest.raises(ValueError):
            SitemapParser(session, **kwargs)
