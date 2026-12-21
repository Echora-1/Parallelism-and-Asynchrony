import asyncio
import logging
from collections.abc import Mapping, Set
from itertools import count
from typing import Any, NamedTuple

from crawler.urls import normalize_url

logger = logging.getLogger(__name__)


class QueueItem(NamedTuple):
    sort_key: int
    seq: int
    url: str
    depth: int


class CrawlerQueue:
    def __init__(self) -> None:
        self._seq = count()
        self._visited_urls: set[str] = set()
        # url -> depth: a URL's depth is needed only while it is being processed.
        self._in_progress: dict[str, int] = {}
        self._processed_urls: dict[str, Any] = {}
        self._failed_urls: dict[str, str] = {}
        self._blocked_urls: set[str] = set()
        self._queue: asyncio.PriorityQueue[QueueItem] = asyncio.PriorityQueue()
        # Wakes get_next waiters: a URL was added or a page left the in-progress set.
        self._changed = asyncio.Event()

    @property
    def visited_urls(self) -> Set[str]:
        return self._visited_urls

    @property
    def processed_urls(self) -> Mapping[str, Any]:
        return self._processed_urls

    @property
    def failed_urls(self) -> Mapping[str, str]:
        return self._failed_urls

    @property
    def blocked_urls(self) -> Set[str]:
        return self._blocked_urls

    def add_url(self, url: str, priority: int = 0, depth: int = 0) -> bool:
        normalized_url = normalize_url(url)
        if normalized_url is None:
            logger.debug("Skipping invalid URL: %r", url)
            return False

        if normalized_url in self._visited_urls:
            logger.debug("Skipping already seen URL: %s", normalized_url)
            return False

        self._visited_urls.add(normalized_url)
        self._queue.put_nowait(
            QueueItem(sort_key=-priority, seq=next(self._seq), url=normalized_url, depth=depth)
        )
        self._changed.set()
        return True

    async def get_next(self) -> str | None:
        while True:
            queue_size = self._queue.qsize()
            in_progress = len(self._in_progress)
            if queue_size == 0 and in_progress == 0:
                return None

            if queue_size == 0 and in_progress:
                self._changed.clear()
                await self._changed.wait()
            else:
                item = self._queue.get_nowait()
                self._in_progress[item.url] = item.depth
                return item.url

    def depth_of(self, url: str) -> int:
        if url not in self._in_progress:
            raise ValueError(f"URL is not in progress: {url!r}")
        return self._in_progress[url]

    def mark_processed(self, url: str, result: Any = None) -> None:
        self._finish(url)
        self._processed_urls[url] = result

    def mark_failed(self, url: str, error: str) -> None:
        self._finish(url)
        self._failed_urls[url] = error

    def mark_blocked(self, url: str) -> None:
        self._finish(url)
        self._blocked_urls.add(url)

    def get_stats(self) -> dict[str, int]:
        return {
            "queued": self._queue.qsize(),
            "in_progress": len(self._in_progress),
            "processed": len(self._processed_urls),
            "failed": len(self._failed_urls),
            "blocked": len(self._blocked_urls),
            "total_seen": len(self._visited_urls),
        }

    def _finish(self, url: str) -> None:
        if url not in self._in_progress:
            raise ValueError(f"URL is not in progress: {url!r}")
        del self._in_progress[url]
        self._changed.set()
