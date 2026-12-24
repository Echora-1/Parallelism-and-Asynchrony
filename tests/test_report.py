import json
import os
import re
import stat
from pathlib import Path

import pytest

from crawler.report import ReportExporter
from crawler.stats import StatsDict


def make_stats(**overrides: object) -> StatsDict:
    stats: StatsDict = {
        "total_pages": 1284,
        "successful": 1190,
        "failed": 94,
        "blocked": 37,
        "success_rate": 0.9268,
        "started_at": "2026-12-24T04:45:51+00:00",
        "finished_at": "2026-12-24T04:58:03+00:00",
        "duration_sec": 732.4,
        "pages_per_sec": 1.753,
        "avg_page_time_sec": 2.41,
        "status_codes": {"200": 1190, "404": 51, "500": 43},
        "top_domains": [
            {"domain": "a.com", "pages": 1000},
            {"domain": "b.org", "pages": 284},
        ],
        "errors_by_type": {"PermanentError": 51, "ServerError": 43},
    }
    stats.update(overrides)  # type: ignore[typeddict-item]
    return stats


def bar_widths(html: str) -> list[str]:
    return re.findall(r'class="fill" style="width: ([\d.]+)%"', html)


def test_export_to_json_round_trip(tmp_path: Path) -> None:
    stats = make_stats(top_domains=[{"domain": "пример.рф", "pages": 3}])

    path = ReportExporter(stats).export_to_json(tmp_path / "out" / "stats.json")

    assert path == tmp_path / "out" / "stats.json"
    text = path.read_text(encoding="utf-8")
    assert json.loads(text) == stats
    assert "пример.рф" in text  # ensure_ascii=False: readable, not \u escapes


def test_export_to_html_report_writes_file(tmp_path: Path) -> None:
    path = ReportExporter(make_stats()).export_to_html_report(tmp_path / "report.html")

    html = path.read_text(encoding="utf-8")
    assert html.startswith("<!DOCTYPE html>")
    assert '<meta charset="utf-8">' in html


def test_reports_are_readable_by_others(tmp_path: Path) -> None:
    path = ReportExporter(make_stats()).export_to_json(tmp_path / "stats.json")

    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_failed_write_keeps_old_file_and_leaves_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "stats.json"
    target.write_text("old", encoding="utf-8")

    def broken_replace(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError, match="disk full"):
        ReportExporter(make_stats()).export_to_json(target)

    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["stats.json"]


def test_html_shows_kpis() -> None:
    html = ReportExporter(make_stats()).render_html()

    for text in ("1 284", "1 190", "94", "37", "92.7%", "1.75 стр/с", "2.41 с"):
        assert text in html
    assert "12 мин 12 с" in html
    assert "24.12.2026 04:45:51 UTC — 24.12.2026 04:58:03 UTC" in html


def test_html_tables_have_counts_and_shares() -> None:
    html = ReportExporter(make_stats()).render_html()

    assert "Статус-коды ответов" in html
    assert '<td class="name">404</td>' in html
    assert "4.0%" in html  # 51 of 1284 responses
    assert '<td class="name">a.com</td>' in html
    assert "77.9%" in html  # 1000 of 1284 pages
    assert "54.3%" in html  # 51 of 94 failures
    assert 'title="404: 51 из 1284 (4.0%)"' in html


def test_bars_are_scaled_to_the_largest_row() -> None:
    html = ReportExporter(make_stats(errors_by_type={})).render_html()

    # status codes: 1190 is the peak; domains: 1000 is the peak
    assert bar_widths(html) == ["100.0", "4.3", "3.6", "100.0", "28.4"]


def test_empty_sections_say_so() -> None:
    stats = make_stats(
        total_pages=0, successful=0, failed=0, status_codes={}, top_domains=[], errors_by_type={}
    )

    html = ReportExporter(stats).render_html()

    assert html.count("Нет данных") == 3
    assert bar_widths(html) == []


def test_not_started_and_running_periods() -> None:
    assert "Обход не запускался" in ReportExporter(make_stats(started_at=None)).render_html()
    running = ReportExporter(make_stats(finished_at=None)).render_html()
    assert "Начат 24.12.2026 04:45:51 UTC, ещё идёт" in running


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(4.28, "4.3 с"), (59.9, "59.9 с"), (732.4, "12 мин 12 с"), (3725, "1 ч 2 мин")],
)
def test_duration_format(seconds: float, text: str) -> None:
    html = ReportExporter(make_stats(duration_sec=seconds)).render_html()

    assert f'<div class="value">{text}</div>' in html


def test_untrusted_strings_are_escaped() -> None:
    evil = '<script>alert("x")</script>'
    stats = make_stats(top_domains=[{"domain": evil, "pages": 1}], errors_by_type={evil: 1})

    html = ReportExporter(stats, title=evil, settings={"start": evil}).render_html()

    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_settings_table() -> None:
    settings = {"respect_robots": True, "rate_limit": None, "urls": ("https://a.com/",), "x": ()}

    html = ReportExporter(make_stats(), settings=settings).render_html()

    assert "Параметры запуска" in html
    assert "<td>respect_robots</td><td>да</td>" in html
    assert "<td>rate_limit</td><td>—</td>" in html
    assert "<td>urls</td><td>https://a.com/</td>" in html
    assert "<td>x</td><td>—</td>" in html


def test_no_settings_section_by_default() -> None:
    assert "Параметры запуска" not in ReportExporter(make_stats()).render_html()


def test_dark_mode_is_supported() -> None:
    html = ReportExporter(make_stats()).render_html()

    assert "prefers-color-scheme: dark" in html
    assert '[data-theme="dark"]' in html
