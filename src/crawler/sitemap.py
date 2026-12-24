import asyncio
import logging
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Awaitable, Callable

import aiohttp

from crawler.urls import normalize_url

logger = logging.getLogger(__name__)

# The sitemaps.org protocol caps one file at 50 MB uncompressed and 50 000 URLs.
MAX_SITEMAP_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_URLS = 100_000
DEFAULT_MAX_DEPTH = 3
DEFAULT_CONCURRENCY = 4
GZIP_MAGIC = b"\x1f\x8b"


class SitemapError(Exception):
    def __init__(self, url: str, message: str) -> None:
        super().__init__(f"{message}: {url}")
        self.url = url
        self.message = message


class SitemapParser:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_urls: int = DEFAULT_MAX_URLS,
        max_bytes: int = MAX_SITEMAP_BYTES,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        for name, value, minimum in (
            ("max_depth", max_depth, 0),
            ("max_urls", max_urls, 1),
            ("max_bytes", max_bytes, 1),
            ("concurrency", concurrency, 1),
        ):
            if value < minimum:
                raise ValueError(f"{name} must be >= {minimum}, got {value}")
        self._session = session
        self._max_depth = max_depth
        self._max_urls = max_urls
        self._max_bytes = max_bytes
        self._concurrency = concurrency

    async def fetch_sitemap(self, sitemap_url: str) -> list[str]:
        url = normalize_url(sitemap_url)
        if url is None:
            raise SitemapError(sitemap_url, "Not an absolute http(s) URL")
        run = _Run(
            self._download,
            asyncio.Semaphore(self._concurrency),
            visited=set(),
            max_urls=self._max_urls,
            max_depth=self._max_depth,
        )
        # Only the sitemap the caller asked for raises: a broken child of an index is
        # logged and skipped, so one dead link does not throw away the other files.
        await run.collect(url, depth=0)
        if run.truncated:
            logger.warning("Sitemap %s: stopped at max_urls=%d", url, self._max_urls)
        logger.info("Sitemap %s: %d URL(s) from %d file(s)", url, len(run.urls), len(run.visited))
        return list(run.urls)

    async def _download(self, url: str) -> bytes:
        try:
            async with self._session.get(url) as resp:
                resp.raise_for_status()
                raw = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    raw += chunk
                    if len(raw) > self._max_bytes:
                        raise SitemapError(url, f"Larger than {self._max_bytes} bytes")
        except aiohttp.ClientResponseError as e:
            raise SitemapError(url, f"HTTP {e.status}") from e
        except (aiohttp.ClientError, TimeoutError) as e:
            raise SitemapError(url, f"Download failed ({type(e).__name__})") from e
        return self._maybe_gunzip(url, bytes(raw))

    def _maybe_gunzip(self, url: str, data: bytes) -> bytes:
        # Check the bytes, not the ".gz" suffix or Content-Type: servers label
        # compressed sitemaps inconsistently, and aiohttp has already undone any
        # Content-Encoding: gzip on its own.
        if not data.startswith(GZIP_MAGIC):
            return data
        decompressor = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
        try:
            # max_length caps the output: a few KB of gzip can expand to gigabytes.
            out = decompressor.decompress(data, self._max_bytes + 1)
        except zlib.error as e:
            raise SitemapError(url, "Corrupt gzip data") from e
        if len(out) > self._max_bytes or decompressor.unconsumed_tail:
            raise SitemapError(url, f"Larger than {self._max_bytes} bytes once decompressed")
        return out


class _Run:
    def __init__(
        self,
        download: Callable[[str], Awaitable[bytes]],
        semaphore: asyncio.Semaphore,
        *,
        visited: set[str],
        max_urls: int,
        max_depth: int,
    ) -> None:
        self._download = download
        self._semaphore = semaphore
        self._max_urls = max_urls
        self._max_depth = max_depth
        self.visited = visited
        self.urls: dict[str, None] = {}
        self.truncated = False

    def child(self) -> "_Run":
        # Children share the visited set and the semaphore with the whole run, but
        # collect into their own dict so the parent can merge them in document order.
        return _Run(
            self._download,
            self._semaphore,
            visited=self.visited,
            max_urls=self._max_urls,
            max_depth=self._max_depth,
        )

    async def collect(self, url: str, depth: int) -> None:
        # Index files may point at each other: remember every file before awaiting,
        # so two tasks never fetch the same one.
        self.visited.add(url)
        async with self._semaphore:
            data = await self._download(url)
        root = _parse_xml(url, data)
        kind = _local_name(root.tag)

        if kind == "urlset":
            self._add_page_urls(url, root)
        elif kind == "sitemapindex":
            await self._collect_children(url, root, depth)
        else:
            raise SitemapError(url, f"Not a sitemap (root element <{kind}>)")

    def _add_page_urls(self, url: str, root: ET.Element) -> None:
        for raw in _locs(root, "url"):
            if len(self.urls) >= self._max_urls:
                self.truncated = True
                return
            page = normalize_url(raw, base=url)
            if page is None:
                logger.debug("Sitemap %s: skipping invalid URL %r", url, raw)
                continue
            self.urls[page] = None

    async def _collect_children(self, url: str, root: ET.Element, depth: int) -> None:
        if depth >= self._max_depth:
            logger.warning("Sitemap index %s: max_depth=%d reached", url, depth)
            return
        children = []
        for raw in _locs(root, "sitemap"):
            child = normalize_url(raw, base=url)
            if child is not None and child not in self.visited:
                self.visited.add(child)
                children.append(child)

        results: dict[str, _Run] = {}
        async with asyncio.TaskGroup() as tg:
            for child in children:
                results[child] = sub = self.child()
                tg.create_task(_collect_child(sub, child, depth + 1))
        # Merge in document order, not completion order: the result must not depend
        # on which server happened to answer first.
        for child in children:
            for page in results[child].urls:
                if len(self.urls) >= self._max_urls:
                    self.truncated = True
                    return
                self.urls[page] = None
            self.truncated |= results[child].truncated


async def _collect_child(run: _Run, url: str, depth: int) -> None:
    # Catching here, inside the task, keeps one failure from cancelling the sibling
    # downloads through the TaskGroup.
    try:
        await run.collect(url, depth)
    except SitemapError as e:
        logger.warning("Skipping sitemap %s", e)


def _parse_xml(url: str, data: bytes) -> ET.Element:
    # Safe with the expat bundled since Python 3.12: external entities are never
    # fetched, and entity-expansion bombs are rejected by its amplification limit.
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise SitemapError(url, f"Invalid XML ({e})") from e


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _locs(root: ET.Element, entry: str) -> list[str]:
    # "{*}" matches any namespace: real sitemaps use the sitemaps.org namespace,
    # but some omit it or use an old one.
    return [
        loc.text.strip()
        for loc in root.iterfind(f"{{*}}{entry}/{{*}}loc")
        if loc.text and loc.text.strip()
    ]
