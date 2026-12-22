"""Демо дня 5: классификация ошибок, повторы с backoff, circuit breaker и отчёт.

Примеры:
    python scripts/errors_demo.py                    # оба сценария на локальном сайте
    python scripts/errors_demo.py --retries 1        # меньше повторов
    python scripts/errors_demo.py --output report.json

Поднимает локальный сайт, где каждая страница ломается по-своему, и прогоняет два сценария:

1. Повторы. Обход страниц с 503, 429 + Retry-After, 500, 404, 403, медленным ответом,
   не-HTML и недоступным портом: видно, что повторяется, что нет и с какими паузами.
2. Circuit breaker. Домен отвечает 503 на всё: после нескольких сбоев запросы к нему
   перестают уходить, а когда сайт «оживает», пробный запрос снова открывает дорогу.

Статистика ошибок обоих сценариев сохраняется в JSON-отчёт.
"""

import argparse
import asyncio
import json
import logging
import socket
import sys
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import aiofiles
from aiohttp import web

from crawler.circuit_breaker import CircuitBreaker
from crawler.client import AsyncCrawler
from crawler.error_stats import ErrorStats
from crawler.retry import RetryStrategy

type Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

BREAKER_RECOVERY = 2.0


class DemoSite:
    def __init__(self) -> None:
        self.hits: Counter[str] = Counter()
        self.flaky_failures = 2
        self.rate_limited = True
        self.slow_delays = [0.8, 0.7]
        self.down = True


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Обработка ошибок и повторы")
    p.add_argument("--retries", type=int, default=3, help="максимум повторов на запрос")
    p.add_argument("--base-delay", type=float, default=0.2, help="пауза перед первым повтором, с")
    p.add_argument(
        "--output",
        type=Path,
        default=Path("crawl_output/errors_report.json"),
        help="куда сохранить отчёт",
    )
    return p.parse_args()


def html(body: str) -> web.Response:
    return web.Response(text=f"<html><body>{body}</body></html>", content_type="text/html")


def build_app(site: DemoSite, refused_url: str) -> web.Application:
    @web.middleware
    async def count(request: web.Request, handler: Handler) -> web.StreamResponse:
        site.hits[f"{request.host.split(':')[0]}{request.path}"] += 1
        return await handler(request)

    async def index(request: web.Request) -> web.Response:
        paths = ["/ok", "/flaky", "/limited", "/broken", "/missing", "/forbidden"]
        paths += ["/slow", "/data.json", refused_url]
        return html("".join(f'<a href="{p}">{p}</a>' for p in paths))

    async def ok(request: web.Request) -> web.Response:
        return html("all good")

    async def flaky(request: web.Request) -> web.Response:
        if site.flaky_failures > 0:
            site.flaky_failures -= 1
            return web.Response(status=503)
        return html("recovered")

    async def limited(request: web.Request) -> web.Response:
        if site.rate_limited:
            site.rate_limited = False
            return web.Response(status=429, headers={"Retry-After": "1"})
        return html("thanks for waiting")

    async def broken(request: web.Request) -> web.Response:
        return web.Response(status=500)

    async def missing(request: web.Request) -> web.Response:
        return web.Response(status=404)

    async def forbidden(request: web.Request) -> web.Response:
        return web.Response(status=403)

    async def slow(request: web.Request) -> web.Response:
        if site.slow_delays:
            await asyncio.sleep(site.slow_delays.pop(0))
        return html("slow but fine")

    async def data(request: web.Request) -> web.Response:
        return web.json_response({"not": "html"})

    async def shaky_page(request: web.Request) -> web.Response:
        if site.down:
            return web.Response(status=503)
        return html("back online")

    app = web.Application(middlewares=[count])
    app.add_routes(
        [
            web.get("/", index),
            web.get("/ok", ok),
            web.get("/flaky", flaky),
            web.get("/limited", limited),
            web.get("/broken", broken),
            web.get("/missing", missing),
            web.get("/forbidden", forbidden),
            web.get("/slow", slow),
            web.get("/data.json", data),
            web.get("/shaky/{n}", shaky_page),
        ]
    )
    return app


def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def start_site(site: DemoSite) -> tuple[web.AppRunner, int]:
    refused_url = f"http://127.0.0.1:{unused_port()}/refused"
    runner = web.AppRunner(build_app(site, refused_url), access_log=None)
    await runner.setup()
    tcp = web.TCPSite(runner, "127.0.0.1", 0)
    await tcp.start()
    return runner, runner.addresses[0][1]


class ErrorLogFilter(logging.Filter):
    """Повторы, отказы и переходы breaker'а; обычные «Fetching ...» только шумят."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        retried = message.startswith("Fetched ") and " after " in message
        return record.levelno >= logging.WARNING or retried or message.startswith("Circuit ")


def setup_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("  📝 %(message)s"))
    handler.addFilter(ErrorLogFilter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])


async def retries_scenario(args: argparse.Namespace, port: int) -> AsyncCrawler:
    print("\n=== Сценарий 1: повторы и классификация ошибок ===\n")
    strategy = RetryStrategy(
        max_retries=args.retries, base_delay=args.base_delay, timeout_factor=2.0
    )
    crawler = AsyncCrawler(max_concurrent=5, max_depth=1, read_timeout=0.5, retry_strategy=strategy)
    async with crawler:
        await crawler.crawl([f"http://127.0.0.1:{port}/"], max_pages=20)
    return crawler


async def breaker_scenario(site: DemoSite, port: int) -> tuple[AsyncCrawler, CircuitBreaker]:
    print("\n=== Сценарий 2: circuit breaker ===\n")
    breaker = CircuitBreaker(failure_threshold=3, window=10.0, recovery_timeout=BREAKER_RECOVERY)
    crawler = AsyncCrawler(max_concurrent=1, circuit_breaker=breaker)
    shaky = [f"http://localhost:{port}/shaky/{n}" for n in range(8)]
    async with crawler:
        print("  Домен localhost лежит: отвечает 503 на всё.")
        await crawler.fetch_urls(shaky)
        sent = sum(v for k, v in site.hits.items() if k.startswith("localhost"))
        print(f"  Из {len(shaky)} запросов до сервера дошло {sent}, остальные отклонил breaker.")

        print(f"\n  Сайт поднялся. Ждём {BREAKER_RECOVERY:.0f} с до пробного запроса...")
        site.down = False
        await asyncio.sleep(BREAKER_RECOVERY)
        pages = await crawler.fetch_urls([f"http://localhost:{port}/shaky/{n}" for n in range(3)])
        print(f"  После восстановления загружено страниц: {len(pages)}")
    return crawler, breaker


def print_stats(title: str, stats: ErrorStats) -> None:
    print(f"\n=== {title} ===")
    print(f"  Ошибок всего:             {stats.total_errors}")
    for name, count in sorted(stats.errors_by_type.items(), key=lambda kv: -kv[1]):
        print(f"    {name:<28} {count}")
    print(f"  Повторов выполнено:       {stats.retries}")
    print(f"  Успешных после повтора:   {stats.successful_retries}")
    print(f"  Среднее время на повтор:  {stats.avg_retry_time:.2f} с")
    if stats.permanent_failures:
        print("  Постоянные ошибки:")
        for url in stats.permanent_failures:
            print(f"    ❌ {stats.failures[url].message}")
    others = [r for r in stats.failures.values() if not r.permanent]
    if others:
        print("  Не загрузились по другим причинам:")
        for record in others:
            print(f"    ⚠️  {record.error_type}, попыток {record.attempts}: {record.url}")


def print_hits(site: DemoSite) -> None:
    print("\n=== Сколько запросов увидел сервер ===")
    for path, count in sorted(site.hits.items()):
        print(f"  {count:>2} × {path}")


async def save_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    async with aiofiles.open(path, "w", encoding="utf-8") as f:
        await f.write(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\n📄 Отчёт сохранён: {path}")


async def run(args: argparse.Namespace) -> None:
    site = DemoSite()
    runner, port = await start_site(site)
    try:
        retry_crawler = await retries_scenario(args, port)
        breaker_crawler, breaker = await breaker_scenario(site, port)
    finally:
        await runner.cleanup()

    print_stats("Статистика сценария 1", retry_crawler.error_stats)
    print_stats("Статистика сценария 2", breaker_crawler.error_stats)
    states = {domain: str(state) for domain, state in breaker.states.items()}
    print(f"  Состояние breaker'а: {states}")
    print_hits(site)

    await save_report(
        args.output,
        {
            "retries": retry_crawler.error_stats.to_dict(),
            "circuit_breaker": {
                **breaker_crawler.error_stats.to_dict(),
                "states": dict(breaker.states),
            },
            "server_hits": dict(sorted(site.hits.items())),
        },
    )


def main() -> None:
    args = parse_args()
    setup_logging()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        sys.exit("\nПрервано.")


if __name__ == "__main__":
    main()
