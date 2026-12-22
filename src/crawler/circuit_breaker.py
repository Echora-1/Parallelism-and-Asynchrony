import logging
import math
import time
from collections import deque
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlparse

from crawler.errors import CircuitOpenError, CrawlerError, NetworkError, TransientError

logger = logging.getLogger(__name__)


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class _Circuit:
    state: CircuitState = CircuitState.CLOSED
    failures: deque[float] = field(default_factory=deque)
    opened_at: float = 0.0
    probe_in_flight: bool = False


def is_domain_failure(error: CrawlerError) -> bool:
    return isinstance(error, TransientError | NetworkError)


class CircuitBreaker:
    def __init__(
        self,
        failure_threshold: int = 5,
        window: float = 30.0,
        recovery_timeout: float = 30.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError(f"failure_threshold must be >= 1, got {failure_threshold}")
        if not (math.isfinite(window) and window > 0):
            raise ValueError(f"window must be a positive finite number, got {window!r}")
        if not (math.isfinite(recovery_timeout) and recovery_timeout >= 0):
            raise ValueError(
                f"recovery_timeout must be a non-negative finite number, got {recovery_timeout!r}"
            )
        self._threshold = failure_threshold
        self._window = window
        self._recovery_timeout = recovery_timeout
        self._clock = clock
        self._circuits: dict[str, _Circuit] = {}

    def state(self, url: str) -> CircuitState:
        circuit = self._circuits.get(_domain(url))
        return circuit.state if circuit is not None else CircuitState.CLOSED

    @property
    def states(self) -> Mapping[str, CircuitState]:
        return {domain: circuit.state for domain, circuit in self._circuits.items()}

    def before_request(self, url: str) -> None:
        domain = _domain(url)
        circuit = self._circuits.get(domain)
        if circuit is None or circuit.state is CircuitState.CLOSED:
            return

        now = self._clock()
        if circuit.state is CircuitState.OPEN:
            remaining = circuit.opened_at + self._recovery_timeout - now
            if remaining > 0:
                raise CircuitOpenError(url, domain, retry_after=remaining)
            self._transition(domain, circuit, CircuitState.HALF_OPEN)

        if circuit.probe_in_flight:
            raise CircuitOpenError(url, domain, retry_after=0.0)
        circuit.probe_in_flight = True

    def record_success(self, url: str) -> None:
        domain = _domain(url)
        circuit = self._circuits.get(domain)
        if circuit is None:
            return
        if circuit.state is CircuitState.HALF_OPEN:
            circuit.probe_in_flight = False
            circuit.failures.clear()
            self._transition(domain, circuit, CircuitState.CLOSED)

    def record_error(self, url: str, error: CrawlerError) -> None:
        if isinstance(error, CircuitOpenError):
            return
        if not is_domain_failure(error):
            # The server did answer (e.g. a 404), so the domain itself is healthy.
            self.record_success(url)
            return

        domain = _domain(url)
        circuit = self._circuits.setdefault(domain, _Circuit())
        now = self._clock()
        if circuit.state is CircuitState.HALF_OPEN:
            circuit.probe_in_flight = False
            self._open(domain, circuit, now)
            return
        if circuit.state is CircuitState.OPEN:
            return

        circuit.failures.append(now)
        while circuit.failures and circuit.failures[0] <= now - self._window:
            circuit.failures.popleft()
        if len(circuit.failures) >= self._threshold:
            self._open(domain, circuit, now)

    @contextmanager
    def guard(self, url: str) -> Generator[None, None, None]:
        self.before_request(url)
        try:
            yield
        except CrawlerError as error:
            self.record_error(url, error)
            raise
        except BaseException:
            # Cancelled or crashed: no verdict on the domain, but a half-open probe
            # must be released, or the domain would stay blocked forever.
            self._release_probe(url)
            raise
        else:
            self.record_success(url)

    def _release_probe(self, url: str) -> None:
        circuit = self._circuits.get(_domain(url))
        if circuit is not None:
            circuit.probe_in_flight = False

    def _open(self, domain: str, circuit: _Circuit, now: float) -> None:
        circuit.opened_at = now
        circuit.failures.clear()
        self._transition(domain, circuit, CircuitState.OPEN)

    def _transition(self, domain: str, circuit: _Circuit, new: CircuitState) -> None:
        old, circuit.state = circuit.state, new
        if new is CircuitState.OPEN:
            logger.warning(
                "Circuit %s -> open for %s: pausing requests for %.1fs",
                old,
                domain,
                self._recovery_timeout,
            )
        else:
            logger.info("Circuit %s -> %s for %s", old, new, domain)


def _domain(url: str) -> str:
    domain = urlparse(url).hostname
    if domain is None:
        raise ValueError(f"URL has no host: {url!r}")
    return domain
