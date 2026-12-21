import pytest

from crawler.user_agents import UserAgentProvider


def test_single_agent_is_always_returned() -> None:
    provider = UserAgentProvider("MyBot/1.0")

    assert provider.primary == "MyBot/1.0"
    assert [provider.next() for _ in range(3)] == ["MyBot/1.0"] * 3


def test_agents_rotate_in_order() -> None:
    provider = UserAgentProvider(["A/1", "B/2", "C/3"])

    assert [provider.next() for _ in range(5)] == ["A/1", "B/2", "C/3", "A/1", "B/2"]


def test_primary_is_first_and_does_not_rotate() -> None:
    provider = UserAgentProvider(["A/1", "B/2"])
    provider.next()
    provider.next()
    provider.next()

    assert provider.primary == "A/1"


def test_whitespace_is_stripped() -> None:
    assert UserAgentProvider("  MyBot/1.0 \n").primary == "MyBot/1.0"


@pytest.mark.parametrize(
    ("agents", "match"),
    [
        ([], "at least one"),
        ("", "empty"),
        ("   ", "empty"),
        (["A/1", ""], "empty"),
        ("MyBot\r\nX-Injected: 1", "control characters"),
        ("Bot\x00", "control characters"),
    ],
)
def test_invalid_agents_are_rejected(agents: str | list[str], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        UserAgentProvider(agents)
