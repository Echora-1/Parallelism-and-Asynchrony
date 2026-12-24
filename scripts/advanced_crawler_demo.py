"""Демо AdvancedCrawler целиком, как в примере из задания.

Примеры:
    python scripts/advanced_crawler_demo.py            # config.yaml из корня проекта
    python scripts/advanced_crawler_demo.py --open     # и открыть отчёт в браузере
    python scripts/advanced_crawler_demo.py --config my.yaml --report crawl_output/my_report.html

Конфиг задаёт стартовые URL, sitemap, лимиты, вежливость, хранилище и логи.
Во время обхода внизу терминала идёт прогресс-бар; в конце пишутся HTML-отчёт
и статистика в JSON.
"""

import argparse
import asyncio
import webbrowser
from pathlib import Path

from crawler import AdvancedCrawler
from crawler.cli import file_link

ROOT = Path(__file__).resolve().parent.parent


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="AdvancedCrawler: конфиг → обход → отчёт")
    p.add_argument("--config", type=Path, default=ROOT / "config.yaml", help="YAML/JSON конфиг")
    p.add_argument(
        "--report",
        type=Path,
        default=Path("crawl_output/advanced_crawler/report.html"),
        help="HTML-отчёт",
    )
    p.add_argument(
        "--stats",
        type=Path,
        default=Path("crawl_output/advanced_crawler/stats.json"),
        help="JSON-статистика",
    )
    p.add_argument("--open", action="store_true", help="открыть отчёт в браузере")
    return p.parse_args()


async def main(args: argparse.Namespace) -> None:
    crawler = AdvancedCrawler.from_config(args.config)

    await crawler.crawl()

    stats = crawler.get_stats()
    print(f"Обработано: {stats['total_pages']} страниц")
    print(f"Успешно: {stats['successful']}")
    print(f"Ошибок: {stats['failed']}")
    print(f"Скорость: {stats['pages_per_sec']:.2f} стр/с за {stats['duration_sec']:.1f} с")

    crawler.export_to_json(args.stats)
    crawler.export_to_html_report(args.report)
    print(f"Отчёт: {file_link(args.report)}")
    await crawler.close()
    if args.open:
        webbrowser.open(file_link(args.report))


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
