import asyncio
import logging
import math
from typing import Self
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import aiohttp

logger = logging.getLogger(__name__)


class RobotsRules:
    def __init__(self, parser: RobotFileParser | None = None) -> None:
        self._parser = parser

    @classmethod
    def from_text(cls, text: str) -> Self:
        parser = RobotFileParser()
        parser.parse(text.splitlines())
        return cls(parser)

    @classmethod
    def allow_all(cls) -> Self:
        return cls()

    def can_fetch(self, url: str, user_agent: str = "*") -> bool:
        if self._parser is None:
            return True
        return self._parser.can_fetch(user_agent, url)

    def crawl_delay(self, user_agent: str = "*") -> float | None:
        if self._parser is None:
            return None
        delay = self._parser.crawl_delay(user_agent)
        return float(delay) if delay is not None else None


class RobotsParser:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        user_agent: str = "*",
        timeout: float = 10.0,
    ) -> None:
        if not (math.isfinite(timeout) and timeout > 0):
            raise ValueError(f"timeout must be a positive finite number, got {timeout!r}")
        self._session = session
        self._user_agent = user_agent
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._tasks: dict[str, asyncio.Task[RobotsRules]] = {}

    async def fetch_robots(self, base_url: str) -> RobotsRules:
        origin = _origin(base_url)
        task = self._tasks.get(origin)
        if task is None:
            task = asyncio.create_task(self._download(origin), name=f"robots:{origin}")
            self._tasks[origin] = task
        # Cancelling one waiter must not cancel the download shared with the others.
        return await asyncio.shield(task)

    async def is_allowed(self, url: str, user_agent: str | None = None) -> bool:
        rules = await self.fetch_robots(url)
        return rules.can_fetch(url, user_agent or self._user_agent)

    def can_fetch(self, url: str, user_agent: str | None = None) -> bool:
        return self._cached_rules(url).can_fetch(url, user_agent or self._user_agent)

    def get_crawl_delay(self, url: str, user_agent: str | None = None) -> float | None:
        return self._cached_rules(url).crawl_delay(user_agent or self._user_agent)

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _cached_rules(self, url: str) -> RobotsRules:
        origin = _origin(url)
        task = self._tasks.get(origin)
        if task is None or not task.done():
            raise RuntimeError(f"robots.txt for {origin} is not loaded; await fetch_robots() first")
        return task.result()

    async def _download(self, origin: str) -> RobotsRules:
        robots_url = f"{origin}/robots.txt"
        try:
            async with self._session.get(robots_url, timeout=self._timeout) as resp:
                if resp.status >= 500:
                    # RFC 9309 suggests treating this as "disallow all"; for a
                    # short-lived crawl we prefer to proceed and rely on rate limits.
                    logger.warning("robots.txt HTTP %d, allowing all: %s", resp.status, robots_url)
                    return RobotsRules.allow_all()
                if resp.status >= 400:
                    logger.info("No robots.txt (HTTP %d): %s", resp.status, robots_url)
                    return RobotsRules.allow_all()
                text = await resp.text(errors="replace")
        except (aiohttp.ClientError, TimeoutError) as e:
            logger.warning(
                "Failed to fetch %s, allowing all: %s: %s", robots_url, type(e).__name__, e
            )
            return RobotsRules.allow_all()

        logger.info("Loaded robots.txt: %s", robots_url)
        return RobotsRules.from_text(text)


def _origin(url: str) -> str:
    parsed = urlparse(url if "://" in url else f"http://{url}")
    host = parsed.hostname
    if not host:
        raise ValueError(f"URL has no host: {url!r}")
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    return f"{parsed.scheme}://{host}{port}"
