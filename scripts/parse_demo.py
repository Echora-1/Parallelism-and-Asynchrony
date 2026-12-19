import asyncio
import json
import logging
import time
from typing import Any

import aiohttp

from crawler.client import AsyncCrawler
from crawler.parser import ParsedPage

URLS = [
    "https://example.com",
    "https://www.python.org",
    "https://docs.python.org/3/",
    "https://httpbin.org/html",
    "https://httpbin.org/json",
    "https://httpbin.org/status/404",
]

PREVIEW = 5


async def parse_or_none(crawler: AsyncCrawler, url: str) -> ParsedPage | None:
    try:
        return await crawler.fetch_and_parse(url)
    except (aiohttp.ClientError, TimeoutError):
        return None


async def parse_all(urls: list[str]) -> dict[str, ParsedPage | None]:
    async with AsyncCrawler(max_concurrent=5) as crawler, asyncio.TaskGroup() as tg:
        tasks = {url: tg.create_task(parse_or_none(crawler, url)) for url in urls}
    return {url: task.result() for url, task in tasks.items()}


def summarize(page: ParsedPage) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "url": page["url"],
        "title": page["title"],
        "text_length": len(page["text"]),
        "links_count": len(page["links"]),
        "links": page["links"][:PREVIEW],
        "images_count": len(page["images"]),
        "headings": [f"h{h['level']}: {h['text']}" for h in page["headings"][:PREVIEW]],
        "tables_count": len(page["tables"]),
        "lists_count": len(page["lists"]),
    }
    if len(page["links"]) > PREVIEW:
        summary["links"].append(f"... и ещё {len(page['links']) - PREVIEW}")
    if page["errors"]:
        summary["errors"] = page["errors"]
    return summary


def _is_skipped(page: ParsedPage) -> bool:
    return any(error.startswith("content-type:") for error in page["errors"])


def _status(page: ParsedPage) -> str:
    if not page["errors"]:
        return "OK"
    if _is_skipped(page):
        return "пропущено (не HTML)"
    return "частично: " + ", ".join(error.split(":")[0] for error in page["errors"])


def print_stats(results: dict[str, ParsedPage | None]) -> None:
    loaded = [page for page in results.values() if page is not None]
    parsed = [page for page in loaded if not _is_skipped(page)]
    width = max(len(url) for url in results)

    print(f"\n  {'URL':<{width}}  {'текст':>8}  {'ссылки':>6}  {'картинки':>8}  статус")
    for url, page in results.items():
        if page is None:
            print(f"  {url:<{width}}  {'-':>8}  {'-':>6}  {'-':>8}  ошибка загрузки")
            continue
        status = _status(page)
        print(
            f"  {url:<{width}}  {len(page['text']):>8}  {len(page['links']):>6}"
            f"  {len(page['images']):>8}  {status}"
        )

    total_links = sum(len(page["links"]) for page in parsed)
    total_text = sum(len(page["text"]) for page in parsed)
    print(f"\n  Ответ получен:         {len(loaded)}/{len(results)}")
    print(f"  Разобрано:             {len(parsed)}/{len(results)}")
    print(f"  Пропущено (не HTML):   {len(loaded) - len(parsed)}")
    print(f"  Всего ссылок:          {total_links}")
    print(f"  Всего текста:          {total_text} символов")
    if parsed:
        print(f"  Средняя длина текста:  {total_text // len(parsed)} символов")


async def main() -> None:
    start = time.perf_counter()
    results = await parse_all(URLS)
    elapsed = time.perf_counter() - start

    print("\n=== Страницы ===")
    for page in results.values():
        if page is not None:
            print(json.dumps(summarize(page), indent=2, ensure_ascii=False))

    print("\n=== Статистика ===")
    print_stats(results)
    print(f"  Время:                 {elapsed:.2f}s")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    asyncio.run(main())
