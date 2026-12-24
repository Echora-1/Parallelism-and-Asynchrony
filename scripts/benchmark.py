"""Тест производительности дня 7: асинхронный краулер против синхронного.

Примеры:
    python scripts/benchmark.py                       # 100/500/1000 страниц, задержка 50 мс
    python scripts/benchmark.py --sizes 100 500 --latency 0.02
    python scripts/benchmark.py --no-sync             # только асинхронный краулер
    python scripts/benchmark.py --profile 1000        # cProfile асинхронного обхода

Сайт генерируется локально и работает в отдельном процессе: страница i ссылается
на i*4+1 … i*4+4, у каждой ~4 КБ текста, сервер отвечает с задержкой --latency,
имитируя сеть. Так замеры воспроизводимы и не нагружают чужие сайты.

Что меряется:
  1. время и скорость: синхронный краулер (urllib + BeautifulSoup, по одной
     странице) против AsyncCrawler на одном и том же сайте;
  2. пик памяти Python-объектов (tracemalloc) — отдельным прогоном, потому что
     tracemalloc сам замедляет код в несколько раз;
  3. масштабируемость: 100 / 500 / 1000 страниц и разный max_concurrent.
"""

import argparse
import asyncio
import cProfile
import logging
import multiprocessing as mp
import pstats
import time
import tracemalloc
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

from aiohttp import web
from bs4 import BeautifulSoup

from crawler.client import AsyncCrawler

BRANCHING = 4
FILLER = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. " * 70  # ~4 KB
OUTPUT = Path("crawl_output/benchmark.md")


# --- локальный сайт в отдельном процессе ---


def build_site(pages: int, latency: float) -> web.Application:
    async def page(request: web.Request) -> web.Response:
        i = int(request.match_info["i"])
        if i >= pages:
            raise web.HTTPNotFound()
        if latency:
            await asyncio.sleep(latency)
        children = range(i * BRANCHING + 1, min(i * BRANCHING + BRANCHING, pages - 1) + 1)
        links = "".join(f'<li><a href="/p/{c}">Page {c}</a></li>' for c in children)
        html = (
            f"<html><head><title>Page {i}</title></head><body><h1>Page {i}</h1>"
            f'<p>{FILLER}</p><ul>{links}<li><a href="/p/0">Home</a></li></ul></body></html>'
        )
        return web.Response(text=html, content_type="text/html")

    app = web.Application()
    app.router.add_get("/p/{i}", page)
    return app


def serve(pages: int, latency: float, ports: "mp.Queue[int]") -> None:
    async def run() -> None:
        runner = web.AppRunner(build_site(pages, latency), access_log=None)
        await runner.setup()
        # A big backlog: the synchronous crawler opens a new connection per request.
        site = web.TCPSite(runner, "127.0.0.1", 0, backlog=1024)
        await site.start()
        ports.put(runner.addresses[0][1])
        await asyncio.Event().wait()

    asyncio.run(run())


class LocalSite:
    def __init__(self, pages: int, latency: float) -> None:
        ports: mp.Queue[int] = mp.Queue()
        self._process = mp.Process(target=serve, args=(pages, latency, ports), daemon=True)
        self._process.start()
        self.start_url = f"http://127.0.0.1:{ports.get(timeout=10)}/p/0"

    def stop(self) -> None:
        self._process.terminate()
        self._process.join(5)


# --- два краулера ---


def sync_crawl(start_url: str, max_pages: int) -> int:
    queue, seen, done = deque([start_url]), {start_url}, 0
    while queue and done < max_pages:
        url = queue.popleft()
        with urllib.request.urlopen(url, timeout=10) as resp:
            html = resp.read().decode("utf-8", "replace")
        soup = BeautifulSoup(html, "lxml")
        _ = soup.title.string if soup.title else None
        done += 1
        for a in soup.find_all("a", href=True):
            link = urljoin(url, str(a["href"]))
            if link not in seen:
                seen.add(link)
                queue.append(link)
    return done


async def async_crawl(start_url: str, max_pages: int, concurrency: int) -> int:
    async with AsyncCrawler(max_concurrent=concurrency, max_depth=50) as crawler:
        pages = await crawler.crawl([start_url], max_pages=max_pages, on_progress=lambda _: None)
    return len(pages)


# --- замеры ---


@dataclass
class Result:
    crawler: str
    pages: int
    concurrency: int | None
    seconds: float
    peak_mb: float

    @property
    def pages_per_sec(self) -> float:
        return self.pages / self.seconds


def measure(run: Callable[[], int]) -> tuple[int, float, float]:
    start = time.perf_counter()
    done = run()
    seconds = time.perf_counter() - start

    tracemalloc.start()
    run()
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return done, seconds, peak / 1024 / 1024


def bench_sync(site: LocalSite, pages: int) -> Result:
    done, seconds, peak = measure(lambda: sync_crawl(site.start_url, pages))
    return Result("sync (urllib)", done, None, seconds, peak)


def bench_async(site: LocalSite, pages: int, concurrency: int) -> Result:
    done, seconds, peak = measure(
        lambda: asyncio.run(async_crawl(site.start_url, pages, concurrency))
    )
    return Result("AsyncCrawler", done, concurrency, seconds, peak)


def table(results: list[Result], baseline: dict[int, float]) -> str:
    rows = [
        "| Crawler | Pages | max_concurrent | Time, s | Pages/s | Peak memory, MB | Speed-up |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in results:
        speedup = baseline[r.pages] / r.seconds if r.pages in baseline else None
        rows.append(
            f"| {r.crawler} | {r.pages} | {r.concurrency or '—'} | {r.seconds:.2f} "
            f"| {r.pages_per_sec:.1f} | {r.peak_mb:.1f} "
            f"| {f'{speedup:.1f}x' if speedup else '—'} |"
        )
    return "\n".join(rows)


def profile(site: LocalSite, pages: int, concurrency: int) -> None:
    profiler = cProfile.Profile()
    profiler.enable()
    asyncio.run(async_crawl(site.start_url, pages, concurrency))
    profiler.disable()
    stats = pstats.Stats(profiler).strip_dirs().sort_stats("tottime")
    stats.print_stats(25)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="AsyncCrawler против синхронного краулера")
    p.add_argument("--sizes", type=int, nargs="+", default=[100, 500, 1000], help="число страниц")
    p.add_argument(
        "--concurrency", type=int, nargs="+", default=[5, 10, 20, 50], help="max_concurrent"
    )
    p.add_argument("--latency", type=float, default=0.05, help="задержка ответа сервера, с")
    p.add_argument("--no-sync", action="store_true", help="не запускать синхронный краулер")
    p.add_argument("--profile", type=int, metavar="PAGES", help="только cProfile на N страниц")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    logging.basicConfig(level=logging.ERROR)
    site = LocalSite(max(args.sizes + [args.profile or 0]), args.latency)
    try:
        if args.profile:
            profile(site, args.profile, max(args.concurrency))
            return

        print(f"Сайт: {site.start_url}, задержка ответа {args.latency * 1000:.0f} мс\n")
        # Warm-up: imports, lxml and the first connections would otherwise be billed
        # to whichever crawler happens to run first.
        sync_crawl(site.start_url, 10)
        asyncio.run(async_crawl(site.start_url, 10, 10))
        baseline: dict[int, float] = {}
        by_size: list[Result] = []
        for pages in args.sizes:
            if not args.no_sync:
                r = bench_sync(site, pages)
                baseline[pages] = r.seconds
                by_size.append(r)
                print(f"  sync   {pages:>5} стр: {r.seconds:6.2f} с")
            r = bench_async(site, pages, concurrency=20)
            by_size.append(r)
            print(f"  async  {pages:>5} стр: {r.seconds:6.2f} с")

        largest = max(args.sizes)
        by_concurrency = []
        for concurrency in args.concurrency:
            r = bench_async(site, largest, concurrency)
            by_concurrency.append(r)
            print(f"  async  {largest:>5} стр, max_concurrent={concurrency}: {r.seconds:6.2f} с")

        report = (
            f"Local site, {args.latency * 1000:.0f} ms response latency, "
            f"~4 KB per page.\n\n### Sync vs async (max_concurrent=20)\n\n"
            f"{table(by_size, baseline)}\n\n### Concurrency ({largest} pages)\n\n"
            f"{table(by_concurrency, baseline)}\n"
        )
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(report, encoding="utf-8")
        print(f"\n{report}\nСохранено в {OUTPUT}")
    finally:
        site.stop()


if __name__ == "__main__":
    main()
