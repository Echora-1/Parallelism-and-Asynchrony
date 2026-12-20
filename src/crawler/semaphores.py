import asyncio
import logging
from collections import Counter
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


class SemaphoreManager:
    def __init__(self, global_limit: int = 10, per_domain_limit: int = 2) -> None:
        if global_limit < 1:
            raise ValueError(f"global_limit must be >= 1, got {global_limit}")
        if per_domain_limit < 1:
            raise ValueError(f"per_domain_limit must be >= 1, got {per_domain_limit}")
        self._global_semaphore = asyncio.Semaphore(global_limit)
        self._per_domain_limit = per_domain_limit
        self._domain_semaphores: dict[str, asyncio.Semaphore] = {}
        self._active_total = 0
        self._active_by_domain: Counter[str] = Counter()

    @asynccontextmanager
    async def acquire(self, url: str) -> AsyncGenerator[None]:
        domain = urlparse(url).hostname
        if domain is None:
            raise ValueError(f"URL has no host: {url!r}")

        async with self._get_domain_semaphore(domain), self._global_semaphore:
            self._active_total += 1
            self._active_by_domain[domain] += 1
            try:
                yield
            finally:
                self._active_total -= 1
                self._active_by_domain[domain] -= 1
                if self._active_by_domain[domain] == 0:
                    del self._active_by_domain[domain]

    def _get_domain_semaphore(self, domain: str) -> asyncio.Semaphore:
        if domain not in self._domain_semaphores:
            self._domain_semaphores[domain] = asyncio.Semaphore(self._per_domain_limit)
        return self._domain_semaphores[domain]

    @property
    def active_total(self) -> int:
        return self._active_total

    @property
    def active_by_domain(self) -> dict[str, int]:
        return dict(self._active_by_domain)
