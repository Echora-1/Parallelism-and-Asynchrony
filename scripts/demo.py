import asyncio
import contextlib
import logging
import time

import aiohttp

from crawler.client import AsyncCrawler

URLS = [
    "https://example.com",
    "https://www.python.org",
    "https://httpbin.org/delay/1",
    "https://httpbin.org/delay/2",
    "https://httpbin.org/delay/3",
    "https://httpbin.org/status/404",
    "https://httpbin.org/status/500",
    "https://nonexistent-domain.invalid",
]


async def fetch_sequential(urls: list[str]) -> dict[str, str]:
    results: dict[str, str] = {}
    async with AsyncCrawler(max_concurrent=1) as crawler:
        for url in urls:
            with contextlib.suppress(aiohttp.ClientError, TimeoutError):
                results[url] = await crawler.fetch_url(url)
    return results


async def fetch_parallel(urls: list[str]) -> dict[str, str]:
    async with AsyncCrawler(max_concurrent=10) as crawler:
        return await crawler.fetch_urls(urls)


def print_report(urls: list[str], results: dict[str, str]) -> None:
    width = max(len(url) for url in urls)
    for url in urls:
        if url in results:
            status = f"OK      {len(results[url]):>8} chars"
        else:
            status = "FAILED  (see log above)"
        print(f"  {url:<{width}}  {status}")
    print(f"  Loaded {len(results)}/{len(urls)} pages")


async def main() -> None:
    print("\n=== Sequential ===")
    start = time.perf_counter()
    sequential = await fetch_sequential(URLS)
    sequential_time = time.perf_counter() - start
    print_report(URLS, sequential)

    print("\n=== Parallel ===")
    start = time.perf_counter()
    parallel = await fetch_parallel(URLS)
    parallel_time = time.perf_counter() - start
    print_report(URLS, parallel)

    print("\n=== Summary ===")
    print(f"  Sequential: {sequential_time:6.2f}s")
    print(f"  Parallel:   {parallel_time:6.2f}s")
    print(f"  Speedup:    {sequential_time / parallel_time:6.2f}x")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    asyncio.run(main())
