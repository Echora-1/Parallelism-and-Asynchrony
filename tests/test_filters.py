import re

import pytest

from crawler.filters import URLFilter

START = ["https://a.com/", "https://docs.b.com/start"]


def test_no_rules_accepts_everything() -> None:
    f = URLFilter(START)
    assert f("https://other.org/x")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://a.com/page", True),
        ("http://a.com/page", True),  # схема не важна, важен хост
        ("https://docs.b.com/other", True),  # хост второго стартового URL
        ("https://b.com/", False),
        ("https://www.a.com/", False),  # сравнение хостов точное
        ("https://evil.com/?next=a.com", False),
    ],
)
def test_same_domain_only(url: str, expected: bool) -> None:
    assert URLFilter(START, same_domain_only=True)(url) is expected


def test_exclude_patterns() -> None:
    f = URLFilter(START, exclude_patterns=[r"\.pdf$", "/admin/"])
    assert f("https://a.com/doc.html")
    assert not f("https://a.com/doc.pdf")
    assert not f("https://a.com/admin/users")


def test_include_patterns() -> None:
    f = URLFilter(START, include_patterns=["/blog/", "/news/"])
    assert f("https://a.com/blog/post-1")
    assert f("https://a.com/news/today")
    assert not f("https://a.com/about")


def test_exclude_wins_over_include() -> None:
    f = URLFilter(START, include_patterns=["/blog/"], exclude_patterns=["/drafts/"])
    assert f("https://a.com/blog/post")
    assert not f("https://a.com/blog/drafts/post")


def test_all_rules_together() -> None:
    f = URLFilter(
        START, same_domain_only=True, include_patterns=["/blog/"], exclude_patterns=[r"\?"]
    )
    assert f("https://a.com/blog/post")
    assert not f("https://other.com/blog/post")
    assert not f("https://a.com/blog/post?page=2")
    assert not f("https://a.com/about")


def test_invalid_pattern_fails_at_construction() -> None:
    with pytest.raises(re.error):
        URLFilter(START, include_patterns=["(unclosed"])
