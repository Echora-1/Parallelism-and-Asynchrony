import asyncio
import logging
from collections.abc import Callable
from typing import TypedDict
from urllib.parse import urldefrag, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

logger = logging.getLogger(__name__)

ALLOWED_SCHEMES = frozenset({"http", "https"})

_TABLE_ROWS = ":scope > tr, :scope > thead > tr, :scope > tbody > tr, :scope > tfoot > tr"


class PageMetadata(TypedDict):
    title: str | None
    description: str | None
    keywords: list[str]


class ImageInfo(TypedDict):
    src: str
    alt: str | None


class Heading(TypedDict):
    level: int
    text: str


class TableData(TypedDict):
    headers: list[str]
    rows: list[list[str]]


class ListData(TypedDict):
    ordered: bool
    items: list[str]


class ParsedPage(TypedDict):
    url: str
    title: str | None
    text: str
    links: list[str]
    metadata: PageMetadata
    images: list[ImageInfo]
    headings: list[Heading]
    tables: list[TableData]
    lists: list[ListData]
    errors: list[str]


def empty_page(url: str) -> ParsedPage:
    return ParsedPage(
        url=url,
        title=None,
        text="",
        links=[],
        metadata=PageMetadata(title=None, description=None, keywords=[]),
        images=[],
        headings=[],
        tables=[],
        lists=[],
        errors=[],
    )


def _normalize_url(base: str, raw: str) -> str | None:
    raw = raw.strip()
    if not raw:
        return None

    try:
        url, _fragment = urldefrag(urljoin(base, raw))
        parsed = urlparse(url)
        hostname = parsed.hostname
    except ValueError:
        logger.debug("Skipping unparsable URL %r (base %s)", raw, base)
        return None

    if parsed.scheme not in ALLOWED_SCHEMES or not hostname:
        return None
    return url


def _attr(tag: Tag, name: str) -> str | None:
    value = tag.get(name)
    return value if isinstance(value, str) else None


def _clean(text: str) -> str:
    return " ".join(text.split())


class HTMLParser:
    async def parse_html(self, html: str, url: str) -> ParsedPage:
        return await asyncio.to_thread(self._parse_sync, html, url)

    def _parse_sync(self, html: str, url: str) -> ParsedPage:
        page = empty_page(url)

        if not html.strip():
            logger.warning("Empty document: %s", url)
            page["errors"].append("document: empty")
            return page

        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception as e:
            logger.warning("Cannot parse %s: %s: %s", url, type(e).__name__, e)
            page["errors"].append(f"document: {type(e).__name__}: {e}")
            return page

        errors = page["errors"]
        page["links"] = self._safe("links", url, lambda: self.extract_links(soup, url), [], errors)
        page["metadata"] = self._safe(
            "metadata", url, lambda: self.extract_metadata(soup), page["metadata"], errors
        )
        page["title"] = page["metadata"]["title"]
        page["text"] = self._safe("text", url, lambda: self.extract_text(soup), "", errors)
        page["images"] = self._safe(
            "images", url, lambda: self.extract_images(soup, url), [], errors
        )
        page["headings"] = self._safe(
            "headings", url, lambda: self.extract_headings(soup), [], errors
        )
        page["tables"] = self._safe("tables", url, lambda: self.extract_tables(soup), [], errors)
        page["lists"] = self._safe("lists", url, lambda: self.extract_lists(soup), [], errors)
        return page

    @staticmethod
    def _safe[T](name: str, url: str, func: Callable[[], T], default: T, errors: list[str]) -> T:
        try:
            return func()
        except Exception as e:
            logger.warning("Extractor %r failed for %s", name, url, exc_info=True)
            errors.append(f"{name}: {type(e).__name__}: {e}")
            return default

    def extract_links(
        self,
        soup: BeautifulSoup,
        base_url: str,
        *,
        same_domain_only: bool = False,
    ) -> list[str]:
        base_url = self._resolve_base(soup, base_url)
        base_host = urlparse(base_url).hostname

        links: dict[str, None] = {}
        for tag in soup.select("a[href]"):
            href = _attr(tag, "href")
            if href is None:
                continue

            url = _normalize_url(base_url, href)
            if url is None:
                continue
            if same_domain_only and urlparse(url).hostname != base_host:
                continue

            links[url] = None

        return list(links)

    def extract_text(self, soup: BeautifulSoup, selector: str | None = None) -> str:
        if selector is not None:
            root = soup.select_one(selector)
            if root is None:
                return ""
        else:
            root = soup.body or soup

        return _clean(root.get_text(separator=" ", strip=True))

    def extract_metadata(self, soup: BeautifulSoup) -> PageMetadata:
        title = soup.title.get_text(strip=True) if soup.title else ""
        if not title:
            title = self._meta_content(soup, 'meta[property="og:title"]') or ""

        keywords = self._meta_content(soup, 'meta[name="keywords" i]') or ""

        return PageMetadata(
            title=_clean(title) or None,
            description=self._meta_content(soup, 'meta[name="description" i]'),
            keywords=[kw.strip() for kw in keywords.split(",") if kw.strip()],
        )

    def extract_images(self, soup: BeautifulSoup, base_url: str) -> list[ImageInfo]:
        base_url = self._resolve_base(soup, base_url)
        images: list[ImageInfo] = []
        for tag in soup.select("img"):
            raw = _attr(tag, "src") or _attr(tag, "data-src")
            src = _normalize_url(base_url, raw) if raw else None
            if src is None:
                continue
            images.append(ImageInfo(src=src, alt=_attr(tag, "alt")))
        return images

    def extract_headings(self, soup: BeautifulSoup) -> list[Heading]:
        headings: list[Heading] = []
        for tag in soup.select("h1, h2, h3"):
            text = _clean(tag.get_text(" ", strip=True))
            if text:
                headings.append(Heading(level=int(tag.name[1]), text=text))
        return headings

    def extract_tables(self, soup: BeautifulSoup) -> list[TableData]:
        tables: list[TableData] = []
        for table in soup.select("table"):
            rows: list[list[str]] = []
            headers: list[str] = []
            for tr in table.select(_TABLE_ROWS):
                cells = tr.select(":scope > th, :scope > td")
                values = [_clean(cell.get_text(" ", strip=True)) for cell in cells]
                if not any(values):
                    continue
                if not headers and not rows and all(cell.name == "th" for cell in cells):
                    headers = values
                else:
                    rows.append(values)
            if headers or rows:
                tables.append(TableData(headers=headers, rows=rows))
        return tables

    def extract_lists(self, soup: BeautifulSoup) -> list[ListData]:
        lists: list[ListData] = []
        for lst in soup.select("ul, ol"):
            items = [_clean(li.get_text(" ", strip=True)) for li in lst.select(":scope > li")]
            items = [item for item in items if item]
            if items:
                lists.append(ListData(ordered=lst.name == "ol", items=items))
        return lists

    @staticmethod
    def _resolve_base(soup: BeautifulSoup, page_url: str) -> str:
        tag = soup.select_one("base[href]")
        href = _attr(tag, "href") if tag is not None else None
        if href is None:
            return page_url
        return _normalize_url(page_url, href) or page_url

    @staticmethod
    def _meta_content(soup: BeautifulSoup, selector: str) -> str | None:
        tag = soup.select_one(selector)
        content = _attr(tag, "content") if tag is not None else None
        if content is None:
            return None
        return _clean(content) or None
