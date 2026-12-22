"""Демо дня 4: вежливый обход — robots.txt, rate limiting, задержки и статистика.

Примеры:
    python scripts/politeness_demo.py                       # локальный демо-сайт с robots.txt
    python scripts/politeness_demo.py --rps 5 --jitter 0    # быстрее и без случайных пауз
    python scripts/politeness_demo.py https://quotes.toscrape.com/ --max-pages 10

Без аргументов поднимает локальный сайт, где robots.txt запрещает /private и /admin
и задаёт Crawl-delay: 1, — так видно и блокировку, и соблюдение задержек.
"""

import argparse
import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from typing import NamedTuple

from aiohttp import web

from crawler.client import AsyncCrawler, CrawlProgress
from crawler.retry import RetryStrategy

DEMO_ROBOTS = """\
User-agent: *
Disallow: /private
Disallow: /admin
Crawl-delay: 1
"""

DEMO_LINKS: dict[str, list[str]] = {
    "/": ["/catalog", "/about", "/private/data", "/admin", "/contact"],
    "/catalog": ["/catalog/1", "/catalog/2", "/"],
    "/catalog/1": ["/catalog"],
    "/catalog/2": ["/catalog"],
    "/about": ["/"],
    "/contact": ["/"],
    "/private/data": [],
    "/admin": ["/admin/users"],
    "/admin/users": [],
}


class Hit(NamedTuple):
    at: float
    path: str
    user_agent: str


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Вежливый обход сайта")
    p.add_argument("start_url", nargs="?", help="стартовый URL (по умолчанию — локальный сайт)")
    p.add_argument("--rps", type=float, default=2.0, help="запросов в секунду на домен")
    p.add_argument("--min-delay", type=float, default=0.5, help="минимальная пауза, с")
    p.add_argument("--jitter", type=float, default=0.2, help="случайная добавка к паузе, с")
    p.add_argument("--user-agent", default="PoliteBot/1.0", help="User-Agent")
    p.add_argument("--no-robots", action="store_true", help="не соблюдать robots.txt")
    p.add_argument("--retries", type=int, default=2, help="повторов при 429/5xx/таймауте")
    p.add_argument("--max-pages", type=int, default=20, help="лимит страниц")
    p.add_argument("--depth", type=int, default=3, help="максимальная глубина")
    return p.parse_args()


async def start_demo_site(hits: list[Hit]) -> tuple[web.AppRunner, str]:
    @web.middleware
    async def track(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]
    ) -> web.StreamResponse:
        hits.append(Hit(time.monotonic(), request.path, request.headers.get("User-Agent", "")))
        return await handler(request)

    async def page(request: web.Request) -> web.Response:
        links = "".join(f'<li><a href="{h}">{h}</a></li>' for h in DEMO_LINKS[request.path])
        html = f"<html><head><title>{request.path}</title></head><body><ul>{links}</ul></body>"
        return web.Response(text=html, content_type="text/html")

    async def robots(request: web.Request) -> web.Response:
        return web.Response(text=DEMO_ROBOTS)

    app = web.Application(middlewares=[track])
    app.add_routes([web.get(path, page) for path in DEMO_LINKS])
    app.router.add_get("/robots.txt", robots)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    return runner, f"http://127.0.0.1:{port}/"


def print_progress(p: CrawlProgress) -> None:
    print(
        f"\r  📄 {p.processed:>3} обработано  🚫 {p.blocked:>2} заблокировано  "
        f"❌ {p.failed:>2} ошибок  ⚡ {p.requests_per_sec:4.2f} req/s  "
        f"⏱ пауза {p.avg_interval:4.2f}s  ({p.elapsed:4.1f}s)",
        end="",
        flush=True,
    )


class PolitenessLogFilter(logging.Filter):
    """Пропускает только события вежливости и предупреждения: «Fetching ...» затёр бы прогресс."""

    KEYWORDS = ("robots.txt", "Crawl-delay", "Retry", "after")

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return record.levelno >= logging.WARNING or any(k in message for k in self.KEYWORDS)


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("\n  📝 %(message)s"))
    handler.addFilter(PolitenessLogFilter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])


async def run(args: argparse.Namespace) -> None:
    hits: list[Hit] = []
    runner: web.AppRunner | None = None
    start_url = args.start_url
    if start_url is None:
        runner, start_url = await start_demo_site(hits)

    crawler = AsyncCrawler(
        max_concurrent=5,
        max_depth=args.depth,
        requests_per_second=args.rps,
        min_delay=args.min_delay,
        jitter=args.jitter,
        respect_robots=not args.no_robots,
        user_agent=args.user_agent,
        retry_strategy=RetryStrategy(max_retries=args.retries),
    )
    print(f"=== Вежливый обход: {start_url} ===")
    print(
        f"  rps={args.rps}  min_delay={args.min_delay}s  jitter={args.jitter}s  "
        f"robots={'нет' if args.no_robots else 'да'}  UA={args.user_agent!r}\n"
    )
    try:
        async with crawler:
            await crawler.crawl(
                [start_url],
                max_pages=args.max_pages,
                same_domain_only=True,
                on_progress=print_progress,
                progress_interval=0.5,
            )
    finally:
        if runner is not None:
            await runner.cleanup()
    print()

    print_summary(crawler)
    if hits:
        print_timeline(hits)


def print_summary(crawler: AsyncCrawler) -> None:
    stats = crawler.rate_stats
    print("\n=== Статистика ===")
    print(f"  Страниц обработано:        {len(crawler.processed_urls)}")
    print(f"  HTTP-запросов (без robots): {stats.total_requests}")
    print(f"  Средняя пауза между ними:  {stats.avg_interval:.2f} с")
    print(f"  Средняя скорость:          {stats.requests_per_sec:.2f} req/s")
    print(f"  Заблокировано robots.txt:  {stats.blocked_count}")
    for url in sorted(crawler.blocked_urls):
        print(f"    🚫 {url}")
    if crawler.failed_urls:
        print(f"  Ошибок: {len(crawler.failed_urls)}")
        for url, reason in sorted(crawler.failed_urls.items()):
            print(f"    ❌ {reason:<20} {url}")


def print_timeline(hits: list[Hit]) -> None:
    """Что видел сервер: момент каждого запроса и пауза с предыдущим (кроме robots.txt)."""
    print("\n=== Запросы глазами сервера ===")
    start = hits[0].at
    previous: float | None = None
    for hit in hits:
        if hit.path == "/robots.txt":
            print(f"  +{hit.at - start:5.2f}s  {hit.path:<14}  (правила, вне лимита)")
            continue
        gap = f"пауза {hit.at - previous:4.2f}s" if previous is not None else "первый запрос"
        print(f"  +{hit.at - start:5.2f}s  {hit.path:<14}  {gap}   UA={hit.user_agent}")
        previous = hit.at


def main() -> None:
    args = parse_args()
    setup_logging()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        sys.exit("\nПрервано.")


if __name__ == "__main__":
    main()
