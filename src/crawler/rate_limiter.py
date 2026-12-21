import asyncio
import math
import random
import time
from dataclasses import dataclass, field

from crawler.delays import jittered


@dataclass(slots=True)
class _DomainState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_allowed: float = 0.0
    min_interval: float = 0.0


class RateLimiter:
    def __init__(
        self,
        requests_per_second: float | None = 1.0,
        per_domain: bool = True,
        *,
        min_interval: float = 0.0,
        jitter: float = 0.0,
        rng: random.Random | None = None,
    ) -> None:
        if requests_per_second is not None and not (
            math.isfinite(requests_per_second) and requests_per_second > 0
        ):
            raise ValueError(
                f"requests_per_second must be a positive finite number or None, "
                f"got {requests_per_second!r}"
            )
        _require_non_negative("min_interval", min_interval)
        _require_non_negative("jitter", jitter)

        base = 1.0 / requests_per_second if requests_per_second is not None else 0.0
        self._interval = max(base, min_interval)
        self._per_domain = per_domain
        self._jitter = jitter
        self._rng = rng
        self._next_global = 0.0
        self._domains: dict[str, _DomainState] = {}

    def set_min_interval(self, domain: str, seconds: float) -> None:
        _require_non_negative("seconds", seconds)
        self._domain(domain).min_interval = seconds

    async def acquire(self, domain: str | None = None) -> None:
        if domain is None:
            if self._per_domain:
                raise ValueError("domain is required when per_domain=True")
            await self._take_global_slot()
            return

        state = self._domain(domain)
        # Holding the lock while sleeping serialises requests to one domain only,
        # and next_allowed is set from the real start time, so a slow global queue
        # can never squeeze two requests to the same domain closer than its interval.
        async with state.lock:
            await _sleep_until(state.next_allowed)
            start = time.monotonic() if self._per_domain else await self._take_global_slot()
            state.next_allowed = start + self._domain_interval(state)

    async def _take_global_slot(self) -> float:
        start = max(time.monotonic(), self._next_global)
        self._next_global = start + jittered(self._interval, self._jitter, self._rng)
        await _sleep_until(start)
        return start

    def _domain_interval(self, state: _DomainState) -> float:
        if self._per_domain:
            return jittered(max(self._interval, state.min_interval), self._jitter, self._rng)
        return state.min_interval

    def _domain(self, domain: str) -> _DomainState:
        key = domain.lower()
        if not key:
            raise ValueError("domain must not be empty")
        state = self._domains.get(key)
        if state is None:
            state = self._domains[key] = _DomainState()
        return state


async def _sleep_until(deadline: float) -> None:
    delay = deadline - time.monotonic()
    if delay > 0:
        await asyncio.sleep(delay)


def _require_non_negative(name: str, value: float) -> None:
    if not (math.isfinite(value) and value >= 0):
        raise ValueError(f"{name} must be a non-negative finite number, got {value!r}")
