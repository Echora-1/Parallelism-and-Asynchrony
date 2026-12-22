import aiohttp
import pytest
from aiohttp.client_reqrep import ConnectionKey
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from crawler.errors import (
    CrawlerError,
    NetworkError,
    ParseError,
    PermanentError,
    RateLimitedError,
    RequestTimeoutError,
    ServerError,
    TransientError,
    UnsupportedContentTypeError,
    classify,
    parse_retry_after,
)

URL_STR = "https://example.com/page"


def response_error(
    status: int, headers: dict[str, str] | None = None, message: str = ""
) -> aiohttp.ClientResponseError:
    request_info = aiohttp.RequestInfo(
        url=URL(URL_STR),
        method="GET",
        headers=CIMultiDictProxy(CIMultiDict()),
        real_url=URL(URL_STR),
    )
    return aiohttp.ClientResponseError(
        request_info,
        (),
        status=status,
        message=message,
        headers=CIMultiDictProxy(CIMultiDict(headers or {})),
    )


def connection_key() -> ConnectionKey:
    return ConnectionKey(
        host="example.com",
        port=443,
        is_ssl=True,
        ssl=True,
        proxy=None,
        proxy_auth=None,
        proxy_headers_hash=None,
    )


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (429, RateLimitedError),
        (408, TransientError),
        (502, TransientError),
        (503, TransientError),
        (504, TransientError),
        (500, ServerError),
        (507, ServerError),
        (501, PermanentError),
        (505, PermanentError),
        (400, PermanentError),
        (401, PermanentError),
        (403, PermanentError),
        (404, PermanentError),
        (410, PermanentError),
        (418, PermanentError),
    ],
)
def test_classify_http_status(status: int, expected: type[CrawlerError]) -> None:
    error = classify(response_error(status), URL_STR)

    assert type(error) is expected
    assert error.status == status
    assert error.url == URL_STR


def test_rate_limited_and_server_errors_are_transient() -> None:
    assert isinstance(classify(response_error(429), URL_STR), TransientError)
    assert isinstance(classify(response_error(500), URL_STR), TransientError)


def test_too_many_redirects_is_permanent() -> None:
    exc = aiohttp.TooManyRedirects(response_error(302).request_info, (), status=302)

    assert type(classify(exc, URL_STR)) is PermanentError


@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_is_parsed(status: int) -> None:
    error = classify(response_error(status, {"Retry-After": "7"}), URL_STR)

    assert error is not None
    assert error.retry_after == 7.0


def test_message_includes_status_reason_and_url() -> None:
    error = classify(response_error(404, message="Not Found"), URL_STR)

    assert str(error) == f"HTTP 404 Not Found for {URL_STR}"


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError(),
        aiohttp.ServerTimeoutError("read timeout"),
        aiohttp.ConnectionTimeoutError("connect timeout"),
        aiohttp.SocketTimeoutError("sock_read timeout"),
    ],
)
def test_timeouts_are_request_timeouts(exc: BaseException) -> None:
    error = classify(exc, URL_STR)

    assert type(error) is RequestTimeoutError
    assert isinstance(error, TransientError)


def test_http_408_is_not_a_client_timeout() -> None:
    assert type(classify(response_error(408), URL_STR)) is TransientError


@pytest.mark.parametrize(
    "exc",
    [
        aiohttp.ClientConnectorError(connection_key(), ConnectionRefusedError(61, "refused")),
        aiohttp.ClientConnectorDNSError(connection_key(), OSError(8, "nodename not known")),
        aiohttp.ServerDisconnectedError(),
        aiohttp.ClientOSError(54, "Connection reset by peer"),
        ConnectionResetError(),
    ],
)
def test_connection_failures_are_network_errors(exc: BaseException) -> None:
    assert type(classify(exc, URL_STR)) is NetworkError


@pytest.mark.parametrize(
    "exc",
    [
        aiohttp.ClientSSLError(connection_key(), OSError("certificate verify failed")),
        aiohttp.InvalidURL("not a url"),
        aiohttp.NonHttpUrlClientError("ftp://example.com"),
    ],
)
def test_unfixable_client_errors_are_permanent(exc: BaseException) -> None:
    assert type(classify(exc, URL_STR)) is PermanentError


def test_truncated_body_is_transient() -> None:
    exc = aiohttp.ClientPayloadError("Response payload is not completed")

    assert type(classify(exc, URL_STR)) is TransientError


def test_crawler_error_is_returned_unchanged() -> None:
    original = ParseError(URL_STR, "bad html")

    assert classify(original, URL_STR) is original


@pytest.mark.parametrize("exc", [ValueError("bug"), KeyError("x"), RuntimeError()])
def test_unknown_exceptions_are_not_classified(exc: BaseException) -> None:
    assert classify(exc, URL_STR) is None


def test_raise_from_keeps_original_cause() -> None:
    original = response_error(503)

    with pytest.raises(TransientError) as info:
        try:
            raise original
        except aiohttp.ClientResponseError as e:
            error = classify(e, URL_STR)
            assert error is not None
            raise error from e

    assert info.value.__cause__ is original


def test_unsupported_content_type_is_parse_error() -> None:
    error = UnsupportedContentTypeError(URL_STR, "image/png")

    assert isinstance(error, ParseError)
    assert error.content_type == "image/png"
    assert str(error) == f"Unsupported content type 'image/png' for {URL_STR}"


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        (None, None),
        ({}, None),
        ({"Retry-After": "3"}, 3.0),
        ({"Retry-After": "0.5"}, 0.5),
        ({"Retry-After": "-1"}, None),
        ({"Retry-After": "inf"}, None),
        ({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, None),
    ],
)
def test_parse_retry_after(headers: dict[str, str] | None, expected: float | None) -> None:
    assert parse_retry_after(headers) == expected


def test_unknown_aiohttp_error_is_permanent() -> None:
    error = classify(aiohttp.ClientError("something odd"), URL_STR)

    assert type(error) is PermanentError
    assert str(error) == f"ClientError: something odd for {URL_STR}"
