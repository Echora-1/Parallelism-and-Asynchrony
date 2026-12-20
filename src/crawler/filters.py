import re
from collections.abc import Iterable
from urllib.parse import urlparse


class URLFilter:
    def __init__(
        self,
        start_urls: Iterable[str],
        *,
        same_domain_only: bool = False,
        include_patterns: Iterable[str] = (),
        exclude_patterns: Iterable[str] = (),
    ) -> None:
        self._same_domain_only = same_domain_only
        self._allowed_hosts = frozenset(
            host for url in start_urls if (host := urlparse(url).hostname) is not None
        )
        self._include = [re.compile(p) for p in include_patterns]
        self._exclude = [re.compile(p) for p in exclude_patterns]

    def __call__(self, url: str) -> bool:
        if self._same_domain_only and urlparse(url).hostname not in self._allowed_hosts:
            return False
        if any(p.search(url) for p in self._exclude):
            return False
        return not self._include or any(p.search(url) for p in self._include)
