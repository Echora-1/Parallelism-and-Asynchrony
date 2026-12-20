"""Тесты SemaphoreManager.

Конкурентность проверяем без sleep и сети: задачи заходят в acquire и
«застревают» на asyncio.Event, пока тест не отпустит их. Пока они внутри,
тест смотрит на счётчики. asyncio.sleep(0) — один проход event loop, чтобы
созданные задачи успели дойти до своей точки ожидания.
"""

import asyncio

import pytest

from crawler.semaphores import SemaphoreManager


async def settle() -> None:
    """Даёт всем готовым задачам продвинуться до ближайшего await."""
    for _ in range(5):
        await asyncio.sleep(0)


class Probe:
    """Запускает задачи, которые держат слот до release(), и запоминает пик."""

    def __init__(self, manager: SemaphoreManager) -> None:
        self.manager = manager
        self.release = asyncio.Event()
        self.peak_total = 0
        self.peak_by_domain: dict[str, int] = {}

    async def hold(self, url: str) -> None:
        async with self.manager.acquire(url):
            self.peak_total = max(self.peak_total, self.manager.active_total)
            for domain, n in self.manager.active_by_domain.items():
                self.peak_by_domain[domain] = max(self.peak_by_domain.get(domain, 0), n)
            await self.release.wait()


async def test_per_domain_limit_is_respected() -> None:
    manager = SemaphoreManager(global_limit=10, per_domain_limit=2)
    probe = Probe(manager)

    async with asyncio.TaskGroup() as tg:
        for i in range(5):
            tg.create_task(probe.hold(f"https://a.com/{i}"))
        await settle()

        # 2 внутри, 3 ждут доменный семафор
        assert manager.active_by_domain == {"a.com": 2}
        assert manager.active_total == 2
        probe.release.set()

    assert probe.peak_by_domain == {"a.com": 2}


async def test_global_limit_is_respected() -> None:
    manager = SemaphoreManager(global_limit=3, per_domain_limit=5)
    probe = Probe(manager)

    async with asyncio.TaskGroup() as tg:
        for domain in ("a.com", "b.com", "c.com", "d.com", "e.com"):
            tg.create_task(probe.hold(f"https://{domain}/"))
        await settle()

        assert manager.active_total == 3
        probe.release.set()

    assert probe.peak_total == 3


async def test_busy_domain_does_not_block_other_domains() -> None:
    """Главное свойство порядка «сначала домен, потом глобальный».

    a.com упёрся в свой лимит, его лишние задачи ждут доменный семафор.
    Если бы они при этом держали глобальные слоты (порядок наоборот),
    глобальный лимит был бы исчерпан и b.com не вошёл бы.
    """
    manager = SemaphoreManager(global_limit=3, per_domain_limit=1)
    probe = Probe(manager)

    async with asyncio.TaskGroup() as tg:
        for i in range(5):
            tg.create_task(probe.hold(f"https://a.com/{i}"))
        await settle()
        tg.create_task(probe.hold("https://b.com/"))
        await settle()

        assert manager.active_by_domain == {"a.com": 1, "b.com": 1}
        probe.release.set()


async def test_exception_releases_slots_and_cleans_stats() -> None:
    manager = SemaphoreManager(global_limit=1, per_domain_limit=1)

    with pytest.raises(RuntimeError, match="boom"):
        async with manager.acquire("https://a.com/"):
            raise RuntimeError("boom")

    assert manager.active_total == 0
    assert manager.active_by_domain == {}

    # Слоты действительно свободны: при лимите 1 второй вход не зависает.
    async with asyncio.timeout(1), manager.acquire("https://a.com/"):
        assert manager.active_total == 1


async def test_idle_domain_is_removed_from_stats() -> None:
    manager = SemaphoreManager()

    async with manager.acquire("https://a.com/"):
        assert manager.active_by_domain == {"a.com": 1}

    assert manager.active_by_domain == {}


async def test_active_by_domain_is_a_snapshot() -> None:
    manager = SemaphoreManager()

    async with manager.acquire("https://a.com/"):
        snapshot = manager.active_by_domain
        snapshot["a.com"] = 100  # меняем копию, не внутреннее состояние
        assert manager.active_by_domain == {"a.com": 1}

    # сохранённая ссылка не «поплыла» после выхода из acquire
    assert snapshot == {"a.com": 100}
    assert manager.active_by_domain == {}


async def test_url_without_host_raises() -> None:
    manager = SemaphoreManager()
    with pytest.raises(ValueError, match="no host"):
        async with manager.acquire("/relative/path"):
            pass


@pytest.mark.parametrize(
    ("global_limit", "per_domain_limit"),
    [(0, 1), (1, 0), (-1, 1), (1, -5)],
)
def test_invalid_limits_raise(global_limit: int, per_domain_limit: int) -> None:
    with pytest.raises(ValueError, match="must be >= 1"):
        SemaphoreManager(global_limit=global_limit, per_domain_limit=per_domain_limit)
