"""Демо дня 6: сохранение результатов в JSON Lines, CSV и SQLite.

Примеры:
    python scripts/storage_demo.py                     # 30 статей, вывод в crawl_output/storage
    python scripts/storage_demo.py --articles 200 --batch-size 50
    python scripts/storage_demo.py --output-dir /tmp/storage_demo

Поднимает локальный блог и проходит четыре шага:

1. Обходит его трижды: с JSONStorage, CSVStorage и SQLiteStorage. Для каждого
   хранилища показывает время, статистику записи и размер файла.
2. Обработка ошибок: CSV в cp1251 не может закодировать эмодзи. Одна статья
   отбрасывается, остальные сохраняются, обход не падает.
3. Читает все три файла обратно и проверяет, что в них одни и те же страницы.
4. Статистика по сохранённым данным: SQL-запросы к SQLite (индексы, json_each).
"""

import argparse
import asyncio
import json
import logging
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite
from aiohttp import web

from crawler.client import AsyncCrawler
from crawler.storage.base import DataStorage
from crawler.storage.csv_storage import CSVStorage
from crawler.storage.json_storage import JSONStorage
from crawler.storage.readers import read_records
from crawler.storage.record import CrawlRecord, record_to_dict
from crawler.storage.sqlite_storage import SQLiteStorage

EMOJI_ARTICLE = 7
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Сохранение данных краулера")
    p.add_argument("--articles", type=int, default=30, help="сколько статей в блоге")
    p.add_argument("--batch-size", type=int, default=10, help="размер батча хранилищ")
    p.add_argument(
        "--output-dir", type=Path, default=Path("crawl_output/storage"), help="куда писать файлы"
    )
    return p.parse_args()


def build_app(articles: int) -> web.Application:
    def html(title: str, body: str, description: str = "") -> web.Response:
        meta = f'<meta name="description" content="{description}">' if description else ""
        return web.Response(
            text=f"<html><head><title>{title}</title>{meta}</head><body>{body}</body></html>",
            content_type="text/html",
        )

    async def index(request: web.Request) -> web.Response:
        links = "".join(f'<a href="/articles/{n}">Статья {n}</a>' for n in range(1, articles + 1))
        return html("Блог о краулерах", f"<h1>Все статьи</h1>{links}")

    async def article(request: web.Request) -> web.Response:
        n = int(request.match_info["n"])
        if not 1 <= n <= articles:
            raise web.HTTPNotFound()
        related = {1, (n % articles) + 1, ((n * 7) % articles) + 1} - {n}
        links = "".join(f'<a href="/articles/{r}">см. также {r}</a>' for r in sorted(related))
        rocket = " 🚀" if n == EMOJI_ARTICLE else ""
        text = (
            f'<p>Статья №{n}{rocket}: «кавычки», "двойные", запятые, точки; с запятой.</p>'
            f"<p>Вторая строка,\nс переводом строки и символами &amp; &lt;tag&gt;.</p>"
        )
        return html(f"Статья {n}", text + links, description=f"Описание статьи {n}")

    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/articles/{n}", article)])
    return app


async def start_site(articles: int) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(build_app(articles), access_log=None)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    return runner, f"http://127.0.0.1:{runner.addresses[0][1]}/"


def setup_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("  📝 %(message)s"))
    logging.basicConfig(level=logging.WARNING, handlers=[handler])


async def crawl_into(storage: DataStorage, start_url: str, max_pages: int) -> float:
    started = time.perf_counter()
    async with AsyncCrawler(max_concurrent=10, max_depth=2, storage=storage) as crawler:
        await crawler.crawl([start_url], max_pages=max_pages, on_progress=lambda _: None)
    return time.perf_counter() - started


def print_save_stats(label: str, storage: DataStorage, path: Path, elapsed: float) -> None:
    s = storage.stats
    size = path.stat().st_size / 1024
    print(
        f"  {label:<8} {elapsed:5.2f} с | сохранено {s.saved:>3} | батчей {s.batches:>2} | "
        f"потеряно {s.lost} | {size:7.1f} КБ  {path}"
    )


async def save_scenario(args: argparse.Namespace, start_url: str) -> dict[str, Path]:
    print("\n=== 1. Обход с тремя хранилищами ===\n")
    out = args.output_dir
    max_pages = args.articles + 1
    paths = {
        "JSONL": out / "results.jsonl",
        "CSV": out / "results.csv",
        "SQLite": out / "results.db",
    }
    paths["SQLite"].unlink(missing_ok=True)  # upsert would otherwise keep rows from old runs
    storages: dict[str, DataStorage] = {
        "JSONL": JSONStorage(paths["JSONL"], batch_size=args.batch_size),
        "CSV": CSVStorage(paths["CSV"], encoding="utf-8-sig", batch_size=args.batch_size),
        "SQLite": SQLiteStorage(paths["SQLite"], batch_size=args.batch_size),
    }
    for label, storage in storages.items():
        elapsed = await crawl_into(storage, start_url, max_pages)
        print_save_stats(label, storage, paths[label], elapsed)
    return paths


async def error_scenario(args: argparse.Namespace, start_url: str) -> None:
    print("\n=== 2. Ошибка записи: CSV в cp1251 и эмодзи в статье ===\n")
    path = args.output_dir / "results_cp1251.csv"
    storage = CSVStorage(path, encoding="cp1251", batch_size=args.batch_size)
    elapsed = await crawl_into(storage, start_url, args.articles + 1)
    print()
    print_save_stats("cp1251", storage, path, elapsed)
    print(f"  Ошибки по типам: {dict(storage.stats.errors_by_type)}")
    print("  Обход дошёл до конца: одна статья отброшена, остальные в файле.")


async def read_scenario(paths: dict[str, Path]) -> list[CrawlRecord]:
    print("\n=== 3. Чтение сохранённых данных ===\n")
    loaded: dict[str, list[CrawlRecord]] = {}
    for label, path in paths.items():
        loaded[label] = [r async for r in read_records(path)]
        print(f"  {label:<8} прочитано записей: {len(loaded[label])}")

    # Each format was filled by its own crawl, so only crawled_at may differ between them.
    by_format = {
        label: {r.url: replace(r, crawled_at=EPOCH) for r in records}
        for label, records in loaded.items()
    }
    reference = by_format["SQLite"]
    same = all(records == reference for records in by_format.values())
    verdict = "✅ да" if same else "❌ нет"
    print(f"\n  Во всех трёх форматах одинаковые страницы (кроме crawled_at): {verdict}")

    sample = next(r for r in loaded["SQLite"] if r.url.endswith(f"/articles/{EMOJI_ARTICLE}"))
    shown: dict[str, Any] = record_to_dict(sample)
    shown["text"] = shown["text"][:60] + "…"
    print("\n  Пример записи (форматированный вывод при чтении):\n")
    for line in json.dumps(shown, ensure_ascii=False, indent=2).splitlines():
        print(f"    {line}")
    return loaded["SQLite"]


async def stats_scenario(path: Path) -> None:
    print("\n=== 4. Статистика по сохранённым данным (SQLite) ===\n")
    async with aiosqlite.connect(path) as db:
        total, avg_len, links = await fetch_one(
            db, "SELECT count(*), avg(length(text)), sum(json_array_length(links)) FROM pages"
        )
        print(f"  Страниц: {total}, средняя длина текста: {avg_len:.0f} симв., ссылок: {links}")

        rows = await fetch_all(
            db, "SELECT status_code, count(*) FROM pages GROUP BY status_code ORDER BY 1"
        )
        print(f"  По кодам ответа: {dict(rows)}")

        rows = await fetch_all(
            db,
            "SELECT json_each.value, count(*) AS inbound FROM pages, json_each(pages.links) "
            "GROUP BY json_each.value ORDER BY inbound DESC, json_each.value LIMIT 3",
        )
        print("  Больше всего входящих ссылок:")
        for url, inbound in rows:
            print(f"    {inbound:>3} ← {url}")

        rows = await fetch_all(db, "SELECT url FROM pages ORDER BY crawled_at DESC LIMIT 1")
        plan = await fetch_all(
            db, "EXPLAIN QUERY PLAN SELECT url FROM pages ORDER BY crawled_at DESC LIMIT 1"
        )
        print(f"  Последняя сохранённая: {rows[0][0]}")
        print(f"  План запроса: {plan[0][-1]}")


async def fetch_one(db: aiosqlite.Connection, sql: str) -> tuple[Any, ...]:
    async with db.execute(sql) as cursor:
        row = await cursor.fetchone()
    assert row is not None
    return tuple(row)


async def fetch_all(db: aiosqlite.Connection, sql: str) -> list[tuple[Any, ...]]:
    async with db.execute(sql) as cursor:
        return [tuple(row) for row in await cursor.fetchall()]


async def run(args: argparse.Namespace) -> None:
    runner, start_url = await start_site(args.articles)
    try:
        paths = await save_scenario(args, start_url)
        await error_scenario(args, start_url)
    finally:
        await runner.cleanup()
    await read_scenario(paths)
    await stats_scenario(paths["SQLite"])


def main() -> None:
    args = parse_args()
    if args.articles < EMOJI_ARTICLE:
        sys.exit(f"--articles должно быть не меньше {EMOJI_ARTICLE}")
    setup_logging()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        sys.exit("\nПрервано.")


if __name__ == "__main__":
    main()
