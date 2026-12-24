import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime
from html import escape
from pathlib import Path

from crawler.stats import StatsDict

type Row = tuple[str, int]

CSS = """
.viz-root {
  color-scheme: light;
  --page: #f9f9f9;
  --surface-1: #ffffff;
  --text-primary: #191919;
  --text-secondary: #666666;
  --gridline: #e7e7e7;
  --border: rgba(11, 11, 11, 0.10);
  --series-1: #257de0;
}
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) .viz-root {
    color-scheme: dark;
    --page: #0b0b0b;
    --surface-1: #191919;
    --text-primary: #efefef;
    --text-secondary: #9c9c9c;
    --gridline: #303030;
    --border: rgba(255, 255, 255, 0.10);
    --series-1: #338ced;
  }
}
:root[data-theme="dark"] .viz-root {
  color-scheme: dark;
  --page: #0b0b0b;
  --surface-1: #191919;
  --text-primary: #efefef;
  --text-secondary: #9c9c9c;
  --gridline: #303030;
  --border: rgba(255, 255, 255, 0.10);
  --series-1: #338ced;
}
* { box-sizing: border-box; }
body { margin: 0; }
.viz-root {
  min-height: 100vh;
  padding: 32px 24px 48px;
  background: var(--page);
  color: var(--text-primary);
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
}
main { max-width: 960px; margin: 0 auto; }
h1 { margin: 0 0 4px; font-size: 24px; font-weight: 600; }
h2 { margin: 0 0 12px; font-size: 16px; font-weight: 600; }
.subtitle { margin: 0 0 24px; color: var(--text-secondary); }
.kpis {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
  gap: 12px;
  margin-bottom: 24px;
}
.tile, .card {
  background: var(--surface-1);
  border: 1px solid var(--border);
  border-radius: 8px;
}
.tile { padding: 14px 16px; }
.tile .label { color: var(--text-secondary); font-size: 13px; }
.tile .value { margin-top: 4px; font-size: 22px; font-weight: 600; white-space: nowrap; }
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(420px, 100%), 1fr));
  gap: 16px;
}
.card { padding: 18px 20px; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 6px 0; text-align: left; vertical-align: middle; }
th { color: var(--text-secondary); font-weight: 400; font-size: 13px; }
tbody tr + tr td { border-top: 1px solid var(--gridline); }
td.name { width: 46%; padding-right: 12px; overflow-wrap: anywhere; }
td.bar { width: 30%; padding-right: 12px; }
td.num, th.num {
  padding-left: 10px;
  text-align: right;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
td.share { width: 12%; color: var(--text-secondary); }
.track { height: 8px; }
.fill {
  height: 8px;
  min-width: 2px;
  background: var(--series-1);
  border-radius: 0 4px 4px 0;
}
tbody tr:hover td { background: color-mix(in srgb, var(--series-1) 6%, transparent); }
.empty { margin: 0; color: var(--text-secondary); }
.settings td:first-child { width: 45%; color: var(--text-secondary); }
@media (forced-colors: active) {
  .fill { background: CanvasText; }
}
"""


class ReportExporter:
    def __init__(
        self,
        stats: StatsDict,
        *,
        title: str = "Отчёт краулера",
        settings: Mapping[str, object] | None = None,
    ) -> None:
        self._stats = stats
        self._title = title
        self._settings = dict(settings) if settings is not None else {}

    def export_to_json(self, filename: str | Path) -> Path:
        text = json.dumps(self._stats, ensure_ascii=False, indent=2) + "\n"
        return _write_atomic(Path(filename), text)

    def export_to_html_report(self, filename: str | Path) -> Path:
        return _write_atomic(Path(filename), self.render_html())

    def render_html(self) -> str:
        s = self._stats
        status_rows = list(s["status_codes"].items())
        domain_rows = [(d["domain"], d["pages"]) for d in s["top_domains"]]
        error_rows = list(s["errors_by_type"].items())
        responses = sum(s["status_codes"].values())

        sections = [
            _bar_table("Статус-коды ответов", "Код", status_rows, total=responses),
            _bar_table("Топ доменов", "Домен", domain_rows, total=s["total_pages"]),
            _bar_table("Ошибки по типам", "Тип ошибки", error_rows, total=s["failed"]),
        ]
        if self._settings:
            sections.append(_settings_table(self._settings))

        return (
            "<!DOCTYPE html>\n"
            '<html lang="ru">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f"<title>{escape(self._title)}</title>\n<style>{CSS}</style>\n</head>\n"
            '<body>\n<div class="viz-root">\n<main>\n'
            f"<h1>{escape(self._title)}</h1>\n"
            f'<p class="subtitle">{escape(_period(s))}</p>\n'
            f"{_kpis(s)}\n"
            f'<div class="grid">\n{"".join(sections)}</div>\n'
            "</main>\n</div>\n</body>\n</html>\n"
        )


def _kpis(s: StatsDict) -> str:
    tiles = [
        ("Всего страниц", _int(s["total_pages"])),
        ("Успешно", _int(s["successful"])),
        ("Ошибок", _int(s["failed"])),
        ("Заблокировано robots.txt", _int(s["blocked"])),
        ("Успешность", f"{s['success_rate'] * 100:.1f}%"),
        ("Скорость", f"{s['pages_per_sec']:.2f} стр/с"),
        ("Среднее время страницы", f"{s['avg_page_time_sec']:.2f} с"),
        ("Время работы", _duration(s["duration_sec"])),
    ]
    items = "".join(
        f'<div class="tile"><div class="label">{escape(label)}</div>'
        f'<div class="value">{escape(value)}</div></div>'
        for label, value in tiles
    )
    return f'<section class="kpis" aria-label="Сводка">{items}</section>'


def _bar_table(title: str, column: str, rows: Sequence[Row], *, total: int) -> str:
    heading = f"<h2>{escape(title)}</h2>"
    if not rows:
        return f'<section class="card">{heading}<p class="empty">Нет данных</p></section>\n'

    # Bars are scaled to the largest row, not to the total: they exist to compare the
    # rows with each other. The share column carries the part-of-total reading.
    peak = max(n for _, n in rows) or 1
    body = []
    for name, n in rows:
        share = n / total * 100 if total else 0.0
        width = n / peak * 100
        tip = f"{name}: {n} из {total} ({share:.1f}%)"
        body.append(
            f'<tr title="{escape(tip)}">'
            f'<td class="name">{escape(name)}</td>'
            f'<td class="bar" aria-hidden="true"><div class="track">'
            f'<div class="fill" style="width: {width:.1f}%"></div></div></td>'
            f'<td class="num">{_int(n)}</td>'
            f'<td class="num share">{share:.1f}%</td></tr>'
        )
    return (
        f'<section class="card">{heading}<table>'
        f'<thead><tr><th scope="col">{escape(column)}</th><th></th>'
        '<th scope="col" class="num">Страниц</th><th scope="col" class="num">Доля</th></tr></thead>'
        f"<tbody>{''.join(body)}</tbody></table></section>\n"
    )


def _settings_table(settings: Mapping[str, object]) -> str:
    rows = "".join(
        f"<tr><td>{escape(str(key))}</td><td>{escape(_setting(value))}</td></tr>"
        for key, value in settings.items()
    )
    return (
        '<section class="card"><h2>Параметры запуска</h2>'
        f'<table class="settings"><tbody>{rows}</tbody></table></section>\n'
    )


def _setting(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, list | tuple):
        return ", ".join(map(str, value)) or "—"
    return str(value)


def _period(s: StatsDict) -> str:
    started, finished = s["started_at"], s["finished_at"]
    if started is None:
        return "Обход не запускался"
    if finished is None:
        return f"Начат {_moment(started)}, ещё идёт"
    return f"{_moment(started)} — {_moment(finished)}"


def _moment(iso: str) -> str:
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    zone = moment.tzname() or ""
    return f"{moment:%d.%m.%Y %H:%M:%S} {zone}".rstrip()


def _duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f} с"
    minutes, sec = divmod(round(seconds), 60)
    if minutes < 60:
        return f"{minutes} мин {sec} с"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes} мин"


def _int(n: int) -> str:
    return f"{n:,}".replace(",", "\u00a0")


def _write_atomic(path: Path, text: str) -> Path:
    # A crash mid-write must not leave a half-written report in place of the old one:
    # write next to the target, then rename, which replaces the file in one step.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        # mkstemp creates the file as 0600; a report is meant to be opened and shared.
        os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path
