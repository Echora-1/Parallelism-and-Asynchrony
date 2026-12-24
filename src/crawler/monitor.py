import logging
import shutil
import sys
from collections import deque
from typing import TextIO

from crawler.client import CrawlProgress

BAR_WIDTH = 20
SPEED_WINDOW_SEC = 5.0
PLAIN_INTERVAL_SEC = 5.0
CLEAR_LINE = "\r\x1b[K"


class ProgressMonitor:
    def __init__(
        self,
        stream: TextIO | None = None,
        *,
        live: bool | None = None,
        plain_interval: float = PLAIN_INTERVAL_SEC,
    ) -> None:
        self._stream = stream if stream is not None else sys.stderr
        # A redrawn line only works on a terminal: in a file or a CI log every "\r"
        # frame would pile up, so there each update becomes an ordinary line instead.
        self._live = live if live is not None else _is_tty(self._stream)
        self._plain_interval = plain_interval
        self._total = 0
        self._samples: deque[tuple[float, int]] = deque()
        self._line_visible = False
        self._last_plain: float | None = None
        self._last: CrawlProgress | None = None
        self._guard = _ClearLineFilter(self)
        self._guarded: list[logging.Handler] = []

    def start(self, total: int) -> None:
        if total < 1:
            raise ValueError(f"total must be >= 1, got {total}")
        self._total = total
        self._samples.clear()
        self._line_visible = False
        self._last_plain = None
        self._last = None
        if self._live:
            self._install_log_guard()

    def __call__(self, progress: CrawlProgress) -> None:
        self._last = progress
        self._samples.append((progress.elapsed, _done(progress)))
        # Drop the oldest sample only while the next one still covers the window, so
        # there are always two points to measure between, even with sparse updates.
        while len(self._samples) > 2 and progress.elapsed - self._samples[1][0] >= SPEED_WINDOW_SEC:
            self._samples.popleft()

        if self._live:
            self._draw(self.render(progress))
        elif (
            self._last_plain is None or progress.elapsed - self._last_plain >= self._plain_interval
        ):
            self._last_plain = progress.elapsed
            self._write(self.render(progress) + "\n")

    def finish(self) -> None:
        if self._last is not None:
            line = self.render(self._last)
            if self._live:
                self._draw(line)
                self._write("\n")
            elif self._last_plain != self._last.elapsed:
                self._write(line + "\n")
        self._line_visible = False
        self._remove_log_guard()

    @property
    def current_speed(self) -> float:
        if len(self._samples) < 2:
            return 0.0
        (t0, done0), (t1, done1) = self._samples[0], self._samples[-1]
        return (done1 - done0) / (t1 - t0) if t1 > t0 else 0.0

    def render(self, p: CrawlProgress) -> str:
        done = _done(p)
        # The crawl ends at max_pages or when it runs out of links, whichever comes
        # first, so the known work (done + queued + running) is the honest target.
        target = max(min(self._total, done + p.queued + p.in_progress), done, 1)
        fraction = min(done / target, 1.0)
        filled = round(fraction * BAR_WIDTH)
        bar = "█" * filled + "░" * (BAR_WIDTH - filled)

        speed = self.current_speed
        remaining = target - done
        if remaining == 0:
            eta = "0:00"
        elif speed > 0:
            eta = _clock(remaining / speed)
        else:
            eta = "--:--"

        parts = [
            f"[{bar}] {fraction * 100:3.0f}%",
            f"{done}/{target} стр",
            f"{speed:.1f} стр/с",
            f"осталось {eta}",
            f"активных {p.in_progress}",
            f"ошибок {p.failed}",
        ]
        if p.blocked:
            parts.append(f"robots {p.blocked}")
        return " | ".join(parts)

    def _draw(self, line: str) -> None:
        # A line wider than the terminal wraps, and "\r" then only returns to the
        # start of its last row: the next frame would be drawn below the old one.
        width = shutil.get_terminal_size(fallback=(120, 24)).columns - 1
        self._write(CLEAR_LINE + line[:width])
        self._line_visible = True

    def _clear(self) -> None:
        if self._line_visible:
            self._write(CLEAR_LINE)
            self._line_visible = False

    def _write(self, text: str) -> None:
        self._stream.write(text)
        self._stream.flush()

    def _install_log_guard(self) -> None:
        # Log records going to the same terminal would land in the middle of the
        # progress line. Clearing the line first gives them a clean row; the next
        # update redraws the bar below them.
        for handler in logging.getLogger().handlers:
            if getattr(handler, "stream", None) is self._stream and handler not in self._guarded:
                handler.addFilter(self._guard)
                self._guarded.append(handler)

    def _remove_log_guard(self) -> None:
        while self._guarded:
            self._guarded.pop().removeFilter(self._guard)


class _ClearLineFilter(logging.Filter):
    def __init__(self, monitor: ProgressMonitor) -> None:
        super().__init__()
        self._monitor = monitor

    def filter(self, record: logging.LogRecord) -> bool:
        self._monitor._clear()
        return True


def _done(p: CrawlProgress) -> int:
    return p.processed + p.failed


def _clock(seconds: float) -> str:
    total = round(seconds)
    hours, rest = divmod(total, 3600)
    minutes, sec = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{sec:02d}" if hours else f"{minutes}:{sec:02d}"


def _is_tty(stream: TextIO) -> bool:
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False
