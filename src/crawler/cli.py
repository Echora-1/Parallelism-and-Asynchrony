import argparse
import asyncio
import logging
import sys
import webbrowser
from collections.abc import Sequence
from pathlib import Path

from crawler.advanced import AdvancedCrawler
from crawler.config import LOG_LEVELS, ConfigError, CrawlerConfig
from crawler.logging_setup import setup_logging
from crawler.monitor import ProgressMonitor
from crawler.stats import StatsDict

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_NOTHING_CRAWLED = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130  # 128 + SIGINT, what shells report for Ctrl+C

EPILOG = """\
примеры:
  crawler --urls https://example.com --max-pages 100 --output results.json
  crawler --config config.yaml --max-pages 20 --report report.html
  crawler --sitemaps https://example.com/sitemap.xml --no-respect-robots --rate-limit 2

Флаги переопределяют значения из --config; без --config берутся значения по умолчанию.
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crawler",
        description="Асинхронный веб-краулер.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # Every default is None: "not given" must stay distinguishable from a value,
    # otherwise argparse defaults would silently overwrite the config file.
    sources = parser.add_argument_group("что обходить")
    sources.add_argument("--urls", nargs="+", metavar="URL", help="стартовые URL")
    sources.add_argument(
        "--sitemaps", nargs="+", metavar="URL", help="sitemap.xml как источник URL"
    )
    sources.add_argument("--config", type=Path, metavar="FILE", help="конфиг YAML или JSON")

    limits = parser.add_argument_group("ограничения")
    limits.add_argument("--max-pages", type=int, metavar="N", help="максимум страниц")
    limits.add_argument("--max-depth", type=int, metavar="N", help="максимальная глубина ссылок")
    limits.add_argument("--rate-limit", type=float, metavar="RPS", help="лимит запросов в секунду")
    limits.add_argument(
        "--respect-robots",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="соблюдать robots.txt (--no-respect-robots, чтобы отключить)",
    )

    output = parser.add_argument_group("результаты")
    output.add_argument(
        "--output",
        type=Path,
        metavar="FILE",
        help="куда сохранять страницы: .json/.jsonl, .csv или .db/.sqlite",
    )
    output.add_argument("--report", type=Path, metavar="FILE", help="HTML-отчёт со статистикой")
    output.add_argument(
        "--open", action="store_true", help="открыть HTML-отчёт в браузере после обхода"
    )
    output.add_argument("--stats", type=Path, metavar="FILE", help="статистика в JSON")
    output.add_argument(
        "--log-level", choices=LOG_LEVELS, type=str.upper, help="уровень логов в консоли"
    )
    output.add_argument(
        "--progress",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="показывать прогресс-бар (--no-progress, чтобы отключить)",
    )
    return parser


def load_config(args: argparse.Namespace) -> CrawlerConfig:
    config = CrawlerConfig.from_file(args.config) if args.config else CrawlerConfig()
    return config.with_overrides(
        start_urls=args.urls,
        sitemaps=args.sitemaps,
        max_pages=args.max_pages,
        max_depth=args.max_depth,
        output=args.output,
        respect_robots=args.respect_robots,
        rate_limit=args.rate_limit,
        log_level=args.log_level,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(args)
    except ConfigError as e:
        parser.error(str(e))
    if not config.start_urls and not config.sitemaps:
        parser.error("no start URLs: pass --urls or --sitemaps, or set them in --config")
    if args.open and not args.report:
        parser.error("--open needs --report FILE")

    setup_logging(config.logging)
    try:
        stats = asyncio.run(_run(config, args))
    except KeyboardInterrupt:
        print("\nПрервано (Ctrl+C).", file=sys.stderr)
        return EXIT_INTERRUPTED

    print(_summary(stats, config, args))
    if args.open:
        webbrowser.open(file_link(args.report))
    return EXIT_OK if stats["successful"] else EXIT_NOTHING_CRAWLED


async def _run(config: CrawlerConfig, args: argparse.Namespace) -> StatsDict:
    monitor = ProgressMonitor() if args.progress else None
    async with AdvancedCrawler(config, monitor=monitor) as crawler:
        try:
            await crawler.crawl()
        finally:
            # Written on Ctrl+C or a crash too: the report of a partial crawl is
            # exactly what helps to see where it went wrong.
            if args.stats:
                crawler.export_to_json(args.stats)
            if args.report:
                crawler.export_to_html_report(args.report)
        return crawler.get_stats()


def _summary(stats: StatsDict, config: CrawlerConfig, args: argparse.Namespace) -> str:
    lines = [
        f"Обработано: {stats['total_pages']} страниц "
        f"(успешно {stats['successful']}, ошибок {stats['failed']}, "
        f"заблокировано robots.txt {stats['blocked']}) "
        f"за {stats['duration_sec']:.1f} с, {stats['pages_per_sec']:.2f} стр/с"
    ]
    if config.storage.path is not None:
        lines.append(f"Страницы: {config.storage.path} ({config.storage.format})")
    if args.stats:
        lines.append(f"Статистика: {args.stats}")
    if args.report:
        lines.append(f"Отчёт: {file_link(args.report)}")
    if config.logging.file is not None:
        lines.append(f"Лог: {config.logging.file}")
    return "\n".join(lines)


def file_link(path: Path) -> str:
    # A file:// URL, unlike a bare path, is turned into a clickable link by
    # terminals (iTerm2, VS Code; Terminal.app via right-click → Open URL).
    return path.resolve().as_uri()
