import itertools
from collections.abc import Sequence

DEFAULT_USER_AGENT = "AsyncCrawler/0.1"


class UserAgentProvider:
    def __init__(self, agents: str | Sequence[str]) -> None:
        candidates = (agents,) if isinstance(agents, str) else tuple(agents)
        if not candidates:
            raise ValueError("at least one User-Agent is required")

        validated = tuple(_validate_agent(agent) for agent in candidates)
        self._primary = validated[0]
        self._cycle = itertools.cycle(validated)

    @property
    def primary(self) -> str:
        return self._primary

    def next(self) -> str:
        return next(self._cycle)


def _validate_agent(agent: str) -> str:
    cleaned = agent.strip()
    if not cleaned:
        raise ValueError("User-Agent must not be empty")
    # The value goes straight into an HTTP header: CR/LF would allow header injection.
    if not cleaned.isprintable():
        raise ValueError(f"User-Agent contains control characters: {agent!r}")
    return cleaned
