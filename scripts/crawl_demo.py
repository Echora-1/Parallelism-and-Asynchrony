"""Демо дня 3: обход сайта с ограничением глубины, прогрессом и сохранением данных.

Примеры:
    python scripts/crawl_demo.py
    python scripts/crawl_demo.py https://books.toscrape.com/ --depth 1 --max-pages 30
    python scripts/crawl_demo.py https://quotes.toscrape.com/ --exclude "/login" --include "/page/"

По умолчанию обходит quotes.toscrape.com — учебный сайт, созданный для практики скрапинга.
"""

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from crawler.client import AsyncCrawler, CrawlProgress
from crawler.parser import ParsedPage

DEFAULT_START = ["https://quotes.toscrape.com/"]
DEFAULT_OUTPUT = Path("crawl_output/results.json")


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Асинхронный обход сайта")
    p.add_argument("start_urls", nargs="*", default=DEFAULT_START, help="стартовые URL")
    p.add_argument("--depth", type=int, default=2, help="максимальная глубина (по умолчанию 2)")
    p.add_argument("--max-pages", type=int, default=50, help="лимит страниц (по умолчанию 50)")
    p.add_argument("--concurrency", type=int, default=10, help="глобальный лимит запросов")
    p.add_argument("--per-domain", type=int, default=5, help="лимит запросов на домен")
    p.add_argument(
        "--all-domains", action="store_true", help="ходить и на другие домены (по умолчанию нет)"
    )
    p.add_argument("--include", action="append", default=[], help="regex: только такие URL")
    p.add_argument("--exclude", action="append", default=[], help="regex: пропускать такие URL")
    p.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="куда сохранить JSON")
    return p.parse_args()


def print_progress(p: CrawlProgress) -> None:
    # \r + перезапись одной строки: прогресс обновляется на месте, а не листает экран.
    line = (
        f"\r  📄 обработано {p.processed:>4}  ⏳ в очереди {p.queued:>4}  "
        f"🔄 в работе {p.in_progress:>3}  ❌ ошибок {p.failed:>3}  "
        f"⚡ {p.pages_per_sec:5.1f} стр/с  ⏱ {p.elapsed:5.1f}s"
    )
    print(line, end="", flush=True)


async def run(args: argparse.Namespace) -> tuple[AsyncCrawler, dict[str, ParsedPage]]:
    crawler = AsyncCrawler(
        max_concurrent=args.concurrency,
        max_per_domain=args.per_domain,
        max_depth=args.depth,
    )
    async with crawler:
        results = await crawler.crawl(
            start_urls=args.start_urls,
            max_pages=args.max_pages,
            same_domain_only=not args.all_domains,
            include_patterns=args.include,
            exclude_patterns=args.exclude,
            on_progress=print_progress,
            progress_interval=0.5,
        )
    print()  # закончить строку прогресса
    return crawler, results


def build_report(
    args: argparse.Namespace, crawler: AsyncCrawler, results: dict[str, ParsedPage]
) -> dict[str, Any]:
    progress = crawler.progress()
    return {
        "crawled_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "settings": {
            "start_urls": args.start_urls,
            "max_depth": args.depth,
            "max_pages": args.max_pages,
            "concurrency": args.concurrency,
            "per_domain": args.per_domain,
            "same_domain_only": not args.all_domains,
            "include": args.include,
            "exclude": args.exclude,
        },
        "stats": {
            "processed": len(results),
            "failed": len(crawler.failed_urls),
            "seen": len(crawler.visited_urls),
            "not_crawled": len(crawler.visited_urls) - len(results) - len(crawler.failed_urls),
        },
        "pages": results,
        "failed": dict(crawler.failed_urls),
        "elapsed_sec": round(progress.elapsed, 2),
    }


def print_summary(report: dict[str, Any], output: Path) -> None:
    stats = report["stats"]
    print("\n=== Итог ===")
    print(f"  Обработано:      {stats['processed']}")
    print(f"  Ошибок:          {stats['failed']}")
    print(f"  Найдено URL:     {stats['seen']} (не обойдено из-за лимита: {stats['not_crawled']})")

    pages: dict[str, ParsedPage] = report["pages"]
    if pages:
        print("\n  Первые страницы:")
        for url, page in list(pages.items())[:10]:
            title = (page["title"] or "—")[:50]
            print(f"    {title:<50}  ссылок {len(page['links']):>3}  {url}")

    if report["failed"]:
        print("\n  Ошибки:")
        for url, error in list(report["failed"].items())[:10]:
            print(f"    {error:<25}  {url}")

    print(f"\n  Данные сохранены: {output}")


def save(report: dict[str, Any], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    args = parse_args()
    # Логи краулера — только предупреждения: построчный INFO «Fetching ...» затёр бы прогресс.
    logging.basicConfig(level=logging.WARNING, format="\n%(levelname)s %(name)s: %(message)s")

    print(f"=== Обход: {', '.join(args.start_urls)} (глубина {args.depth}) ===")
    try:
        crawler, results = asyncio.run(run(args))
    except KeyboardInterrupt:
        sys.exit("\nПрервано.")

    report = build_report(args, crawler, results)
    save(report, args.output)
    print_summary(report, args.output)


if __name__ == "__main__":
    main()
