import math
from collections.abc import Mapping

import aiohttp

PERMANENT_SERVER_STATUSES = frozenset({501, 505})
TRANSIENT_STATUSES = frozenset({408, 502, 503, 504})


class CrawlerError(Exception):
    def __init__(
        self,
        url: str,
        message: str = "",
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"{message} for {url}" if message else url)
        self.url = url
        self.message = message
        self.status = status
        self.retry_after = retry_after


class TransientError(CrawlerError):
    pass


class RequestTimeoutError(TransientError):
    pass


class RateLimitedError(TransientError):
    pass


class ServerError(TransientError):
    pass


class PermanentError(CrawlerError):
    pass


class NetworkError(CrawlerError):
    pass


class ParseError(CrawlerError):
    pass


class CircuitOpenError(CrawlerError):
    def __init__(self, url: str, domain: str, retry_after: float) -> None:
        super().__init__(url, f"Circuit open for {domain}", retry_after=retry_after)
        self.domain = domain


class UnsupportedContentTypeError(ParseError):
    def __init__(self, url: str, content_type: str, *, status: int | None = None) -> None:
        super().__init__(url, f"Unsupported content type {content_type!r}", status=status)
        self.content_type = content_type


def classify(exc: BaseException, url: str) -> CrawlerError | None:
    if isinstance(exc, CrawlerError):
        return exc
    if isinstance(exc, aiohttp.ClientResponseError):
        return _classify_status(exc, url)
    # Must come before the connection checks: aiohttp.ServerTimeoutError is both
    # a TimeoutError and a ClientConnectionError, and a timeout is what it means.
    if isinstance(exc, TimeoutError):
        return RequestTimeoutError(url, "Timeout")
    if isinstance(exc, aiohttp.ClientSSLError | aiohttp.InvalidURL | aiohttp.NonHttpUrlClientError):
        return PermanentError(url, _describe(exc))
    if isinstance(exc, aiohttp.ClientConnectionError | ConnectionError):
        return NetworkError(url, _describe(exc))
    if isinstance(exc, aiohttp.ClientPayloadError):
        return TransientError(url, _describe(exc))
    if isinstance(exc, aiohttp.ClientError):
        return PermanentError(url, _describe(exc))
    return None


def _classify_status(exc: aiohttp.ClientResponseError, url: str) -> CrawlerError:
    status = exc.status
    message = f"HTTP {status} {exc.message}".rstrip()
    retry_after = parse_retry_after(exc.headers)

    error_type: type[CrawlerError]
    if status == 429:
        error_type = RateLimitedError
    elif status in TRANSIENT_STATUSES:
        error_type = TransientError
    elif status >= 500 and status not in PERMANENT_SERVER_STATUSES:
        error_type = ServerError
    else:
        error_type = PermanentError

    return error_type(url, message, status=status, retry_after=retry_after)


def parse_retry_after(headers: Mapping[str, str] | None) -> float | None:
    value = headers.get("Retry-After") if headers is not None else None
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None  # the HTTP-date form is not supported
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _describe(exc: BaseException) -> str:
    detail = str(exc)
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
