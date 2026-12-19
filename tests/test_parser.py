import logging

import pytest
from bs4 import BeautifulSoup

from crawler.parser import HTMLParser, TableData

BASE = "https://a.com/blog/post"

VALID_HTML = """
<!DOCTYPE html>
<html>
<head>
  <title>  Demo   page </title>
  <meta name="Description" content="Page description">
  <meta name="keywords" content="python, async,, crawler ">
</head>
<body>
  <h1>Main</h1>
  <p>Hello <b>world</b></p>
  <script>var hidden = 1;</script>
  <style>p { color: red; }</style>
  <h2>Section</h2>
  <img src="/img/a.png" alt="A">
  <img data-src="lazy.png">
  <a href="/about">About</a>
  <a href="https://other.com/x">Other</a>
</body>
</html>
"""


def soup_of(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


@pytest.fixture
def parser() -> HTMLParser:
    return HTMLParser()


async def test_parse_valid_html(parser: HTMLParser) -> None:
    page = await parser.parse_html(VALID_HTML, BASE)

    assert page["url"] == BASE
    assert page["title"] == "Demo page"
    assert page["text"] == "Main Hello world Section About Other"
    assert page["links"] == ["https://a.com/about", "https://other.com/x"]
    assert page["metadata"] == {
        "title": "Demo page",
        "description": "Page description",
        "keywords": ["python", "async", "crawler"],
    }
    assert page["images"] == [
        {"src": "https://a.com/img/a.png", "alt": "A"},
        {"src": "https://a.com/blog/lazy.png", "alt": None},
    ]
    assert page["headings"] == [{"level": 1, "text": "Main"}, {"level": 2, "text": "Section"}]
    assert page["errors"] == []


@pytest.mark.parametrize(
    "html",
    [
        "<html><body><p>unclosed <b>bold <i>italic",
        "<<<div>>> </p></p> &&& <a href=z>link",
        "<table><tr><td>cell</div></span>",
        "just plain text, no tags at all",
        '{"json": true}',
        "\x00\x01 binary-ish � garbage",
    ],
)
async def test_parse_broken_html_does_not_raise(parser: HTMLParser, html: str) -> None:
    page = await parser.parse_html(html, BASE)
    assert page["url"] == BASE
    assert page["errors"] == []


async def test_parse_broken_html_still_extracts_data(parser: HTMLParser) -> None:
    page = await parser.parse_html("<h1>Title<p>text <a href='/x'>link", BASE)
    assert page["links"] == ["https://a.com/x"]
    assert page["headings"][0]["level"] == 1
    assert "text" in page["text"]


@pytest.mark.parametrize("html", ["", "   ", "\n\t"])
async def test_parse_empty_document(
    parser: HTMLParser, html: str, caplog: pytest.LogCaptureFixture
) -> None:
    page = await parser.parse_html(html, BASE)
    assert page["errors"] == ["document: empty"]
    assert page["links"] == []
    assert page["title"] is None
    assert "Empty document" in caplog.text


async def test_failed_extractor_gives_partial_result(
    parser: HTMLParser, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(parser, "extract_images", broken)

    with caplog.at_level(logging.WARNING):
        page = await parser.parse_html(VALID_HTML, BASE)

    assert page["errors"] == ["images: RuntimeError: boom"]
    assert page["images"] == []
    assert page["title"] == "Demo page"
    assert page["links"] == ["https://a.com/about", "https://other.com/x"]
    assert f"Extractor 'images' failed for {BASE}" in caplog.text


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("page", "https://a.com/blog/page"),
        ("./page", "https://a.com/blog/page"),
        ("../img.png", "https://a.com/img.png"),
        ("/about", "https://a.com/about"),
        ("//cdn.com/x", "https://cdn.com/x"),
        ("?q=1", "https://a.com/blog/post?q=1"),
        ("https://other.com/y", "https://other.com/y"),
        ("http://other.com/y", "http://other.com/y"),
        ("  /spaces  ", "https://a.com/spaces"),
        ("/page#section", "https://a.com/page"),
        ("HTTPS://other.com/Y", "https://other.com/Y"),
        ("", None),
        ("   ", None),
        ("mailto:a@b.com", None),
        ("javascript:void(0)", None),
        ("tel:+123", None),
        ("data:text/plain,hi", None),
        ("ftp://files.com/x", None),
        ("http://[::1", None),
        ("http://:80/", None),
    ],
)
def test_link_normalization(parser: HTMLParser, href: str, expected: str | None) -> None:
    soup = soup_of(f'<a href="{href}">x</a>')
    assert parser.extract_links(soup, BASE) == ([expected] if expected else [])


def test_links_without_href_are_skipped(parser: HTMLParser) -> None:
    soup = soup_of('<a>no href</a><a name="anchor">named</a><a href="/ok">ok</a>')
    assert parser.extract_links(soup, BASE) == ["https://a.com/ok"]


def test_links_are_deduplicated_in_order(parser: HTMLParser) -> None:
    soup = soup_of(
        '<a href="/b">1</a><a href="/a">2</a><a href="/b#top">3</a><a href="https://a.com/a">4</a>'
    )
    assert parser.extract_links(soup, BASE) == ["https://a.com/b", "https://a.com/a"]


@pytest.mark.parametrize(
    ("base_href", "expected"),
    [
        ("https://cdn.com/docs/", "https://cdn.com/docs/x"),
        ("/docs/", "https://a.com/docs/x"),
        ("mailto:a@b.com", "https://a.com/blog/x"),
    ],
)
def test_base_tag(parser: HTMLParser, base_href: str, expected: str) -> None:
    soup = soup_of(f'<head><base href="{base_href}"></head><a href="x">x</a>')
    assert parser.extract_links(soup, BASE) == [expected]


def test_same_domain_only(parser: HTMLParser) -> None:
    soup = soup_of(
        '<a href="/in">1</a><a href="https://other.com/out">2</a>'
        '<a href="https://A.COM/upper">3</a>'
    )
    assert parser.extract_links(soup, BASE, same_domain_only=True) == [
        "https://a.com/in",
        "https://A.COM/upper",
    ]


def test_text_skips_script_style_and_title(parser: HTMLParser) -> None:
    soup = soup_of(VALID_HTML)
    text = parser.extract_text(soup)
    assert "hidden" not in text
    assert "color" not in text
    assert "Demo page" not in text


@pytest.mark.parametrize("selector", [None, "#main"])
def test_text_excludes_script_and_style(parser: HTMLParser, selector: str | None) -> None:
    soup = soup_of(
        '<body><div id="main"><p>visible</p>'
        "<script>var x=1</script><style>.a { color: red }</style></div></body>"
    )
    text = parser.extract_text(soup, selector)
    assert text == "visible"
    assert "var x" not in text
    assert "color" not in text


def test_text_collapses_whitespace(parser: HTMLParser) -> None:
    soup = soup_of("<p>  a \n\n\t b  </p><div>c</div>")
    assert parser.extract_text(soup) == "a b c"


def test_text_with_selector(parser: HTMLParser) -> None:
    soup = soup_of('<nav>menu</nav><article id="main"><p>body</p></article>')
    assert parser.extract_text(soup, "#main") == "body"


def test_text_with_missing_selector(parser: HTMLParser) -> None:
    assert parser.extract_text(soup_of("<p>x</p>"), ".nope") == ""


def test_extract_text_does_not_mutate_soup(parser: HTMLParser) -> None:
    soup = soup_of(VALID_HTML)
    parser.extract_text(soup)
    assert soup.select_one("script") is not None


def test_metadata_og_title_fallback(parser: HTMLParser) -> None:
    soup = soup_of('<head><meta property="og:title" content="OG title"></head>')
    assert parser.extract_metadata(soup)["title"] == "OG title"


def test_metadata_missing(parser: HTMLParser) -> None:
    assert parser.extract_metadata(soup_of("<p>no head</p>")) == {
        "title": None,
        "description": None,
        "keywords": [],
    }


def test_metadata_blank_values_are_none(parser: HTMLParser) -> None:
    soup = soup_of('<title>   </title><meta name="description" content="   ">')
    meta = parser.extract_metadata(soup)
    assert meta["title"] is None
    assert meta["description"] is None


def test_images(parser: HTMLParser) -> None:
    soup = soup_of(
        '<img src="a.png" alt="">'
        "<img>"
        '<img src="">'
        '<img src="data:image/png;base64,xxx">'
        '<img src="https://cdn.com/b.png" alt="B">'
    )
    assert parser.extract_images(soup, BASE) == [
        {"src": "https://a.com/blog/a.png", "alt": ""},
        {"src": "https://cdn.com/b.png", "alt": "B"},
    ]


def test_headings_keep_document_order(parser: HTMLParser) -> None:
    soup = soup_of("<h2>B</h2><h1>A</h1><h4>skip</h4><h3> C  <i>it</i></h3><h1>  </h1>")
    assert parser.extract_headings(soup) == [
        {"level": 2, "text": "B"},
        {"level": 1, "text": "A"},
        {"level": 3, "text": "C it"},
    ]


def test_table_with_headers(parser: HTMLParser) -> None:
    soup = soup_of(
        "<table><thead><tr><th>Name</th><th>Age</th></tr></thead>"
        "<tbody><tr><td>Ann</td><td>30</td></tr><tr></tr><tr><td>Bob</td><td>25</td></tr>"
        "</tbody></table>"
    )
    assert parser.extract_tables(soup) == [
        {"headers": ["Name", "Age"], "rows": [["Ann", "30"], ["Bob", "25"]]}
    ]


def test_table_headers_after_empty_first_row(parser: HTMLParser) -> None:
    soup = soup_of("<table><tr><td> </td></tr><tr><th>Name</th></tr><tr><td>Ann</td></tr></table>")
    assert parser.extract_tables(soup) == [TableData(headers=["Name"], rows=[["Ann"]])]


def test_table_th_row_after_data_is_not_header(parser: HTMLParser) -> None:
    soup = soup_of("<table><tr><td>Ann</td></tr><tr><th>Total</th></tr></table>")
    assert parser.extract_tables(soup) == [TableData(headers=[], rows=[["Ann"], ["Total"]])]


def test_table_without_headers(parser: HTMLParser) -> None:
    soup = soup_of("<table><tr><td>1</td><td>2</td></tr></table>")
    assert parser.extract_tables(soup) == [TableData(headers=[], rows=[["1", "2"]])]


def test_nested_table_rows_do_not_leak(parser: HTMLParser) -> None:
    soup = soup_of("<table><tr><td>outer<table><tr><td>inner</td></tr></table></td></tr></table>")
    outer, inner = parser.extract_tables(soup)
    assert len(outer["rows"]) == 1
    assert inner == TableData(headers=[], rows=[["inner"]])


def test_lists(parser: HTMLParser) -> None:
    soup = soup_of("<ul><li>one</li><li>two<ol><li>inner</li></ol></li><li> </li></ul>")
    assert parser.extract_lists(soup) == [
        {"ordered": False, "items": ["one", "two inner"]},
        {"ordered": True, "items": ["inner"]},
    ]
