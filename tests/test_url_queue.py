import asyncio

import pytest

from crawler.url_queue import CrawlerQueue


def assert_invariant(q: CrawlerQueue) -> None:
    s = q.get_stats()
    assert s["total_seen"] == (
        s["queued"] + s["in_progress"] + s["processed"] + s["failed"] + s["blocked"]
    )


async def take_url(q: CrawlerQueue) -> str:
    """get_next() для тестов: URL или падение теста, если очередь неожиданно пуста."""
    url = await q.get_next()
    assert url is not None
    return url


async def settle() -> None:
    """Даёт фоновым задачам дойти до ближайшего await."""
    for _ in range(5):
        await asyncio.sleep(0)


# --- приоритеты и порядок ---


async def test_higher_priority_comes_first() -> None:
    q = CrawlerQueue()
    q.add_url("https://a.com/low", priority=1)
    q.add_url("https://a.com/high", priority=10)

    assert await take_url(q) == "https://a.com/high"
    assert await take_url(q) == "https://a.com/low"


async def test_equal_priority_is_fifo() -> None:
    q = CrawlerQueue()
    urls = ["https://a.com/z", "https://a.com/a", "https://a.com/m"]
    for url in urls:
        q.add_url(url)

    assert [await take_url(q) for _ in urls] == urls


# --- глубина ---


async def test_depth_of_url_in_progress() -> None:
    q = CrawlerQueue()
    q.add_url("https://a.com/start")
    q.add_url("https://a.com/child", depth=2)

    start = await take_url(q)
    child = await take_url(q)

    assert (start, q.depth_of(start)) == ("https://a.com/start", 0)
    assert (child, q.depth_of(child)) == ("https://a.com/child", 2)


async def test_depth_does_not_affect_order() -> None:
    q = CrawlerQueue()
    q.add_url("https://a.com/deep", depth=5)
    q.add_url("https://a.com/shallow", depth=0)

    assert await take_url(q) == "https://a.com/deep"


# --- дубликаты и валидация ---


def test_duplicate_is_rejected() -> None:
    q = CrawlerQueue()
    assert q.add_url("https://a.com/x") is True
    assert q.add_url("https://a.com/x") is False
    assert q.add_url("https://a.com/x#frag") is False

    assert q.get_stats()["queued"] == 1
    assert q.visited_urls == {"https://a.com/x"}


async def test_duplicate_keeps_first_depth() -> None:
    q = CrawlerQueue()
    q.add_url("https://a.com/x", depth=1)
    assert q.add_url("https://a.com/x", depth=0) is False

    url = await take_url(q)
    assert q.depth_of(url) == 1


def test_invalid_url_is_rejected() -> None:
    q = CrawlerQueue()
    assert q.add_url("mailto:me@a.com") is False
    assert q.add_url("/relative") is False
    assert q.get_stats()["total_seen"] == 0


# --- get_next: когда возвращать None ---


async def test_empty_queue_returns_none() -> None:
    assert await CrawlerQueue().get_next() is None


async def test_finished_url_cannot_be_added_again() -> None:
    q = CrawlerQueue()
    q.add_url("https://a.com/x")
    url = await take_url(q)
    q.mark_processed(url)

    assert q.add_url("https://a.com/x") is False
    assert await q.get_next() is None


async def test_get_next_waits_for_links_from_in_progress_page() -> None:
    """Очередь пуста, но страница в работе: get_next ждёт, а не отдаёт None."""
    q = CrawlerQueue()
    q.add_url("https://a.com/")
    page = await take_url(q)

    waiter = asyncio.create_task(q.get_next())
    await settle()
    assert not waiter.done()

    q.add_url("https://a.com/found", depth=1)
    assert await asyncio.wait_for(waiter, 1) == "https://a.com/found"
    assert q.depth_of("https://a.com/found") == 1
    q.mark_processed(page)


async def test_get_next_returns_none_when_last_page_finishes() -> None:
    q = CrawlerQueue()
    q.add_url("https://a.com/")
    page = await take_url(q)

    waiters = [asyncio.create_task(q.get_next()) for _ in range(3)]
    await settle()
    assert not any(w.done() for w in waiters)

    q.mark_failed(page, "HTTP 500")
    assert await asyncio.wait_for(asyncio.gather(*waiters), 1) == [None, None, None]


async def test_one_new_url_goes_to_exactly_one_waiter() -> None:
    q = CrawlerQueue()
    q.add_url("https://a.com/")
    page = await take_url(q)

    waiters = [asyncio.create_task(q.get_next()) for _ in range(2)]
    await settle()

    q.add_url("https://a.com/only")
    await settle()
    done = [w for w in waiters if w.done()]
    assert [w.result() for w in done] == ["https://a.com/only"]

    # второй ждущий получит None, когда закончатся обе страницы в работе
    q.mark_processed(page)
    q.mark_processed("https://a.com/only")
    results = await asyncio.wait_for(asyncio.gather(*waiters), 1)
    assert sorted(results, key=str) == sorted(["https://a.com/only", None], key=str)


# --- состояние и статистика ---


async def test_stats_and_state_through_lifecycle() -> None:
    q = CrawlerQueue()
    for path in ("ok", "bad", "waiting"):
        q.add_url(f"https://a.com/{path}")
    assert_invariant(q)

    ok = await take_url(q)
    bad = await take_url(q)
    assert q.get_stats()["in_progress"] == 2
    assert_invariant(q)

    q.mark_processed(ok, result={"title": "OK"})
    q.mark_failed(bad, "HTTP 500")

    assert q.get_stats() == {
        "queued": 1,
        "in_progress": 0,
        "processed": 1,
        "failed": 1,
        "blocked": 0,
        "total_seen": 3,
    }
    assert q.processed_urls == {ok: {"title": "OK"}}
    assert q.failed_urls == {bad: "HTTP 500"}
    assert_invariant(q)


@pytest.mark.parametrize("method", ["processed", "failed", "blocked", "depth_of"])
def test_url_not_in_progress_raises(method: str) -> None:
    q = CrawlerQueue()
    q.add_url("https://a.com/x")  # в очереди, но не взят через get_next

    with pytest.raises(ValueError, match="not in progress"):
        if method == "processed":
            q.mark_processed("https://a.com/x")
        elif method == "failed":
            q.mark_failed("https://a.com/x", "boom")
        elif method == "blocked":
            q.mark_blocked("https://a.com/x")
        else:
            q.depth_of("https://a.com/x")


async def test_depth_is_forgotten_after_url_is_finished() -> None:
    q = CrawlerQueue()
    q.add_url("https://a.com/x", depth=3)
    url = await take_url(q)
    q.mark_processed(url)

    with pytest.raises(ValueError, match="not in progress"):
        q.depth_of(url)


async def test_blocked_url_leaves_in_progress_and_is_counted() -> None:
    q = CrawlerQueue()
    q.add_url("https://a.com/private")
    url = await take_url(q)

    q.mark_blocked(url)

    assert q.blocked_urls == {url}
    assert q.get_stats()["blocked"] == 1
    assert q.get_stats()["in_progress"] == 0
    assert url not in q.failed_urls
    assert_invariant(q)
    assert await q.get_next() is None
