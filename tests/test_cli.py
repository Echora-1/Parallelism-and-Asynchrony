import asyncio
import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from crawler.advanced import AdvancedCrawler
from crawler.cli import (
    EXIT_INTERRUPTED,
    EXIT_NOTHING_CRAWLED,
    EXIT_OK,
    EXIT_USAGE,
    build_parser,
    load_config,
    main,
)
from crawler.logging_setup import reset_logging

LINKS = {"/": ["/a", "/b"], "/a": ["/missing"], "/b": []}


def make_app() -> web.Application:
    async def page(request: web.Request) -> web.Response:
        body = "".join(f'<a href="{h}">{h}</a>' for h in LINKS[request.path])
        return web.Response(text=f"<html><body>{body}</body></html>", content_type="text/html")

    app = web.Application()
    app.add_routes([web.get(path, page) for path in LINKS])
    return app


@pytest.fixture(scope="module")
def site() -> Iterator[str]:
    """The site runs in its own thread and loop: main() calls asyncio.run() itself,
    so it cannot share the event loop of an async test."""
    loop = asyncio.new_event_loop()
    started = threading.Event()
    runner = web.AppRunner(make_app())
    holder: dict[str, str] = {}

    async def start() -> None:
        await runner.setup()
        tcp = web.TCPSite(runner, "127.0.0.1", 0)
        await tcp.start()
        port = runner.addresses[0][1]
        holder["url"] = f"http://127.0.0.1:{port}"
        started.set()

    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    asyncio.run_coroutine_threadsafe(start(), loop)
    assert started.wait(5)
    yield holder["url"]
    asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(5)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


@pytest.fixture(autouse=True)
def _reset_logging() -> Iterator[None]:
    yield
    reset_logging()


def run(*argv: str) -> int:
    return main(["--no-progress", "--log-level", "ERROR", *argv])


# --- parsing and config ---


def test_unset_flags_are_none() -> None:
    args = build_parser().parse_args([])

    for name in ("urls", "sitemaps", "config", "max_pages", "max_depth", "rate_limit"):
        assert getattr(args, name) is None
    assert args.respect_robots is None
    assert args.progress is True


def test_boolean_flags_have_negative_form() -> None:
    parser = build_parser()

    assert parser.parse_args(["--respect-robots"]).respect_robots is True
    assert parser.parse_args(["--no-respect-robots"]).respect_robots is False
    assert parser.parse_args(["--no-progress"]).progress is False


def test_log_level_is_case_insensitive() -> None:
    assert build_parser().parse_args(["--log-level", "debug"]).log_level == "DEBUG"


def test_flags_override_config_file(tmp_path: Path) -> None:
    config_file = tmp_path / "c.yaml"
    config_file.write_text(
        "start_urls: [https://a.com/]\n"
        "crawl: {max_pages: 50, max_depth: 3, respect_robots: true, rate_limit: 2}\n",
        encoding="utf-8",
    )
    args = build_parser().parse_args(
        ["--config", str(config_file), "--max-pages", "5", "--no-respect-robots"]
    )

    config = load_config(args)

    assert config.crawl.max_pages == 5
    assert config.crawl.respect_robots is False
    assert config.crawl.max_depth == 3  # not given on the command line: file value kept
    assert config.crawl.rate_limit == 2.0
    assert config.start_urls == ("https://a.com/",)


def test_without_config_defaults_are_used() -> None:
    args = build_parser().parse_args(["--urls", "https://a.com/", "--output", "r.csv"])

    config = load_config(args)

    assert config.crawl.max_pages == 100
    assert config.storage.format == "csv"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "no start URLs"),
        (["--urls", "example.com"], "not an absolute http"),
        (["--urls", "https://a.com/", "--max-pages", "0"], "crawl.max_pages must be >= 1"),
        (["--urls", "https://a.com/", "--output", "r.txt"], "cannot infer storage format"),
        (["--config", "missing.yaml"], "cannot read config"),
        (["--urls", "https://a.com/", "--max-pages", "ten"], "invalid int value"),
    ],
)
def test_usage_errors_exit_with_2(
    argv: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        main(argv)

    assert exc.value.code == EXIT_USAGE
    err = capsys.readouterr().err
    assert message in err
    assert err.startswith("usage: crawler")


# --- full runs against the local site ---


def test_crawl_saves_pages_and_reports(
    site: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out, report, stats_file = tmp_path / "pages.jsonl", tmp_path / "r.html", tmp_path / "s.json"

    code = run(
        "--urls", site, "--output", str(out), "--report", str(report), "--stats", str(stats_file)
    )

    assert code == EXIT_OK
    stats = json.loads(stats_file.read_text(encoding="utf-8"))
    assert stats["successful"] == 3
    assert stats["failed"] == 1
    assert len(out.read_text(encoding="utf-8").splitlines()) == 3
    assert "<!DOCTYPE html>" in report.read_text(encoding="utf-8")
    printed = capsys.readouterr().out
    assert "Обработано: 4 страниц (успешно 3, ошибок 1" in printed
    assert f"Страницы: {out} (json)" in printed
    assert f"Отчёт: {report.resolve().as_uri()}" in printed


def test_max_depth_and_max_pages_flags(site: str, tmp_path: Path) -> None:
    stats_file = tmp_path / "s.json"

    run("--urls", site, "--max-depth", "0", "--stats", str(stats_file))
    assert json.loads(stats_file.read_text(encoding="utf-8"))["total_pages"] == 1

    run("--urls", site, "--max-pages", "2", "--stats", str(stats_file))
    assert json.loads(stats_file.read_text(encoding="utf-8"))["total_pages"] == 2


def test_open_shows_report_in_browser(
    site: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    report = tmp_path / "отчёт с пробелом.html"

    run("--urls", site, "--max-pages", "1", "--report", str(report), "--open")

    assert opened == [report.resolve().as_uri()]
    assert opened[0].startswith("file:///")
    assert " " not in opened[0]


def test_open_without_report_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        run("--urls", "https://a.com/", "--open")

    assert exc.value.code == EXIT_USAGE
    assert "--open needs --report" in capsys.readouterr().err


def test_nothing_crawled_exits_with_1(site: str) -> None:
    assert run("--urls", f"{site}/missing") == EXIT_NOTHING_CRAWLED


def test_ctrl_c_exits_with_130_and_still_writes_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def interrupted(self: AdvancedCrawler) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(AdvancedCrawler, "crawl", interrupted)
    report = tmp_path / "partial.html"

    code = run("--urls", "https://a.com/", "--report", str(report))

    assert code == EXIT_INTERRUPTED
    assert report.exists()
    assert "Прервано" in capsys.readouterr().err


def test_python_dash_m_entry_point() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "crawler", "--help"], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0
    assert result.stdout.startswith("usage: crawler")
    assert "--max-pages" in result.stdout
