import asyncio
import io
import json
import logging
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from crawler.config import LoggingSettings
from crawler.logging_setup import reset_logging, setup_logging

log = logging.getLogger("crawler.test")


@pytest.fixture(autouse=True)
def _cleanup() -> Iterator[None]:
    yield
    reset_logging()


def read_lines(path: Path) -> list[str]:
    for handler in logging.getLogger().handlers:
        handler.flush()
    return path.read_text(encoding="utf-8").splitlines()


def test_console_respects_its_level() -> None:
    stream = io.StringIO()
    setup_logging(LoggingSettings(level="INFO"), stream=stream)

    log.debug("hidden")
    log.info("shown")

    output = stream.getvalue()
    assert "shown" in output
    assert "hidden" not in output
    assert re.match(r"\d{2}:\d{2}:\d{2} INFO +crawler\.test: shown", output)


def test_file_gets_debug_while_console_stays_at_warning(tmp_path: Path) -> None:
    stream = io.StringIO()
    log_file = tmp_path / "crawler.log"
    setup_logging(
        LoggingSettings(level="WARNING", file=log_file, file_level="DEBUG"), stream=stream
    )

    log.debug("detail")
    log.warning("problem")

    assert "detail" not in stream.getvalue()
    lines = read_lines(log_file)
    assert len(lines) == 2
    assert re.match(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} DEBUG +\[-\] crawler\.test: detail", lines[0]
    )
    assert "WARNING" in lines[1]


def test_root_level_lets_the_most_verbose_handler_through(tmp_path: Path) -> None:
    setup_logging(LoggingSettings(level="ERROR", file=tmp_path / "x.log", file_level="INFO"))

    assert logging.getLogger().level == logging.INFO


def test_creates_missing_log_directory(tmp_path: Path) -> None:
    log_file = tmp_path / "a" / "b" / "crawler.log"
    setup_logging(LoggingSettings(file=log_file), stream=io.StringIO())

    log.info("hello")

    assert read_lines(log_file)


def test_text_file_shows_asyncio_task_name(tmp_path: Path) -> None:
    log_file = tmp_path / "crawler.log"
    setup_logging(LoggingSettings(file=log_file), stream=io.StringIO())

    async def worker() -> None:
        log.info("inside")

    async def main() -> None:
        await asyncio.create_task(worker(), name="worker-1")

    asyncio.run(main())

    assert "[worker-1] crawler.test: inside" in read_lines(log_file)[-1]


def test_json_file_format(tmp_path: Path) -> None:
    log_file = tmp_path / "crawler.jsonl"
    setup_logging(LoggingSettings(file=log_file, file_format="json"), stream=io.StringIO())

    log.info("страница %s", "/a")
    try:
        raise ValueError("boom")
    except ValueError:
        log.exception("failed")

    first, second = (json.loads(line) for line in read_lines(log_file))
    assert first["message"] == "страница /a"
    assert first["level"] == "INFO"
    assert first["logger"] == "crawler.test"
    assert first["task"] is None
    assert first["time"].endswith("+00:00")
    assert "ValueError: boom" in second["exception"]


def test_file_is_utf8(tmp_path: Path) -> None:
    log_file = tmp_path / "crawler.log"
    setup_logging(LoggingSettings(file=log_file), stream=io.StringIO())

    log.info("Обработано 🚀")

    assert "Обработано 🚀" in read_lines(log_file)[0]


def test_rotation_keeps_backup_count_files(tmp_path: Path) -> None:
    log_file = tmp_path / "crawler.log"
    setup_logging(
        LoggingSettings(file=log_file, max_bytes=200, backup_count=2), stream=io.StringIO()
    )

    for i in range(50):
        log.info("line %d %s", i, "x" * 40)

    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["crawler.log", "crawler.log.1", "crawler.log.2"]
    assert log_file.stat().st_size <= 200


def test_setup_twice_does_not_duplicate_output() -> None:
    first, second = io.StringIO(), io.StringIO()
    setup_logging(LoggingSettings(), stream=first)
    setup_logging(LoggingSettings(), stream=second)

    log.info("once")

    assert first.getvalue() == ""
    assert second.getvalue().count("once") == 1


def test_reset_keeps_foreign_handlers_and_restores_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = logging.getLogger()
    level_before = root.level
    handlers_before = list(root.handlers)

    setup_logging(LoggingSettings(level="DEBUG"), stream=io.StringIO())
    reset_logging()

    assert root.handlers == handlers_before
    assert root.level == level_before
    with caplog.at_level(logging.INFO):
        log.info("still captured")
    assert "still captured" in caplog.text


def test_noisy_aiosqlite_is_quieted(tmp_path: Path) -> None:
    log_file = tmp_path / "crawler.log"
    setup_logging(LoggingSettings(file=log_file, file_level="DEBUG"), stream=io.StringIO())

    logging.getLogger("aiosqlite").debug("executing ...")
    log.debug("ours")

    lines = read_lines(log_file)
    assert len(lines) == 1
    assert "ours" in lines[0]
