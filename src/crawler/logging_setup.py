import json
import logging
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from typing import Any, TextIO

from crawler.config import LoggingSettings

CONSOLE_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
CONSOLE_DATE_FORMAT = "%H:%M:%S"
FILE_FORMAT = "%(asctime)s %(levelname)-8s [%(task)s] %(name)s: %(message)s"

# aiosqlite logs two DEBUG lines per SQL call, including the bound parameters, i.e.
# every stored page: with file_level DEBUG it would drown the crawler's own messages.
QUIET_LOGGERS = {"aiosqlite": logging.WARNING}

_installed: list[logging.Handler] = []
_saved_root_level: list[int] = []


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "task": record.taskName,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            entry["stack"] = self.formatStack(record.stack_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


class _TaskFilter(logging.Filter):
    # taskName is None outside asyncio tasks. Writing "-" into a separate attribute
    # instead of overwriting taskName keeps the record intact for other handlers.
    def filter(self, record: logging.LogRecord) -> bool:
        record.task = record.taskName or "-"
        return True


def setup_logging(settings: LoggingSettings, *, stream: TextIO | None = None) -> None:
    reset_logging()

    console = logging.StreamHandler(stream)
    console.setLevel(settings.level)
    console.setFormatter(logging.Formatter(CONSOLE_FORMAT, CONSOLE_DATE_FORMAT))
    handlers: list[logging.Handler] = [console]

    if settings.file is not None:
        settings.file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            settings.file,
            maxBytes=settings.max_bytes,
            backupCount=settings.backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(settings.file_level)
        if settings.file_format == "json":
            file_handler.setFormatter(JsonFormatter())
        else:
            file_handler.setFormatter(logging.Formatter(FILE_FORMAT))
            file_handler.addFilter(_TaskFilter())
        handlers.append(file_handler)

    root = logging.getLogger()
    _saved_root_level.append(root.level)
    # The root level is a gate in front of every handler: it must let through the
    # most verbose level any handler wants, the handlers then filter on their own.
    root.setLevel(min(handler.level for handler in handlers))
    for handler in handlers:
        root.addHandler(handler)
        _installed.append(handler)

    for name, level in QUIET_LOGGERS.items():
        logging.getLogger(name).setLevel(level)


def reset_logging() -> None:
    # Only our own handlers are removed: others on the root logger (pytest's caplog,
    # an embedding application's) are not ours to touch.
    root = logging.getLogger()
    while _installed:
        handler = _installed.pop()
        root.removeHandler(handler)
        handler.close()
    if _saved_root_level:
        root.setLevel(_saved_root_level.pop())
