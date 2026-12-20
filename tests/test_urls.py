import pytest

from crawler.urls import normalize_url


@pytest.mark.parametrize(
    ("raw", "base", "expected"),
    [
        # абсолютный URL без base остаётся как есть
        ("https://a.com/page", "", "https://a.com/page"),
        # фрагмент отбрасывается — это та же страница
        ("https://a.com/page#top", "", "https://a.com/page"),
        # относительная ссылка разрешается относительно base
        ("/about", "https://a.com/page", "https://a.com/about"),
        ("next", "https://a.com/dir/page", "https://a.com/dir/next"),
        # пробелы по краям игнорируются
        ("  https://a.com/x  ", "", "https://a.com/x"),
    ],
)
def test_normalize_url_valid(raw: str, base: str, expected: str) -> None:
    assert normalize_url(raw, base) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "mailto:me@a.com",
        "javascript:void(0)",
        "ftp://a.com/file",
        "/relative-without-base",  # без base нет хоста
        "http://[::1",  # urlparse бросает ValueError
    ],
)
def test_normalize_url_rejects(raw: str) -> None:
    assert normalize_url(raw) is None


def test_normalize_url_is_idempotent() -> None:
    once = normalize_url("/a#frag", "https://a.com/")
    assert once is not None
    assert normalize_url(once) == once
