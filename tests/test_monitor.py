import io
import logging
import os
from collections.abc import Iterator

import pytest

from crawler.client import CrawlProgress
from crawler.monitor import CLEAR_LINE, ProgressMonitor


def progress(
    elapsed: float,
    processed: int,
    *,
    failed: int = 0,
    queued: int = 50,
    in_progress: int = 4,
    blocked: int = 0,
) -> CrawlProgress:
    return CrawlProgress(
        processed=processed,
        failed=failed,
        queued=queued,
        in_progress=in_progress,
        elapsed=elapsed,
        pages_per_sec=0.0,
        blocked=blocked,
    )


def make(live: bool, total: int = 100) -> tuple[ProgressMonitor, io.StringIO]:
    stream = io.StringIO()
    monitor = ProgressMonitor(stream, live=live)
    monitor.start(total=total)
    return monitor, stream


@pytest.fixture(autouse=True)
def wide_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.get_terminal_size", lambda fallback: os.terminal_size((200, 50)))


def test_render_shows_all_fields() -> None:
    monitor, _ = make(live=False)
    monitor(progress(0.0, 0))
    p = progress(2.0, 40, failed=2, queued=60, in_progress=7, blocked=3)
    monitor(p)

    line = monitor.render(p)

    assert line.startswith("[" + "█" * 8 + "░" * 12 + "]  42%")
    assert "42/100 стр" in line
    assert "21.0 стр/с" in line
    assert "осталось 0:03" in line  # 58 pages at 21 pages/s
    assert "активных 7" in line
    assert "ошибок 2" in line
    assert "robots 3" in line


def test_target_is_known_work_when_smaller_than_max_pages() -> None:
    monitor, _ = make(live=False, total=100)

    line = monitor.render(progress(1.0, 10, queued=5, in_progress=5))

    assert "10/20 стр" in line
    assert " 50%" in line


def test_finished_crawl_is_full_even_below_max_pages() -> None:
    monitor, _ = make(live=False, total=100)

    line = monitor.render(progress(3.0, 30, queued=0, in_progress=0))

    assert "30/30 стр" in line
    assert "100%" in line
    assert "осталось 0:00" in line


def test_eta_unknown_without_speed() -> None:
    monitor, _ = make(live=False)

    assert "осталось --:--" in monitor.render(progress(0.0, 0))


def test_current_speed_uses_recent_window_only() -> None:
    monitor, _ = make(live=False)
    monitor(progress(0.0, 0))
    monitor(progress(1.0, 100))  # a fast start...
    for t in range(2, 9):
        monitor(progress(float(t), 100 + (t - 1)))  # ...then 1 page/s

    assert monitor.current_speed == pytest.approx(1.0)


def test_eta_with_hours() -> None:
    monitor, _ = make(live=False, total=100_000)
    monitor(progress(0.0, 0, queued=100_000))
    p = progress(10.0, 10, queued=100_000)
    monitor(p)

    assert "осталось 27:46:30" in monitor.render(p)  # 99 990 pages at 1 page/s


def test_live_mode_redraws_one_line() -> None:
    monitor, stream = make(live=True)

    monitor(progress(0.0, 0))
    monitor(progress(1.0, 5))
    monitor.finish()

    out = stream.getvalue()
    assert out.count(CLEAR_LINE) == 3  # two updates + the final frame
    assert out.count("\n") == 1  # only finish() moves to a new line
    assert out.endswith("\n")


def test_plain_mode_prints_lines_at_most_every_interval() -> None:
    stream = io.StringIO()
    monitor = ProgressMonitor(stream, live=False, plain_interval=5.0)
    monitor.start(total=100)

    for t in range(12):
        monitor(progress(float(t), t))
    monitor.finish()

    lines = stream.getvalue().splitlines()
    assert len(lines) == 4  # t=0, 5, 10 and the final state at t=11
    assert CLEAR_LINE not in stream.getvalue()
    assert "11/" in lines[-1]


def test_plain_mode_does_not_repeat_last_line_on_finish() -> None:
    monitor, stream = make(live=False)

    monitor(progress(0.0, 3))
    monitor.finish()

    assert len(stream.getvalue().splitlines()) == 1


def test_finish_without_updates_prints_nothing() -> None:
    monitor, stream = make(live=True)

    monitor.finish()

    assert stream.getvalue() == ""


def test_non_terminal_stream_defaults_to_plain() -> None:
    stream = io.StringIO()
    ProgressMonitor(stream)(progress(0.0, 1))

    assert CLEAR_LINE not in stream.getvalue()


def test_live_line_is_cut_to_terminal_width(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shutil.get_terminal_size", lambda fallback: os.terminal_size((40, 10)))
    monitor, stream = make(live=True)

    monitor(progress(0.0, 1))

    assert len(stream.getvalue().removeprefix(CLEAR_LINE)) == 39


def test_sparse_updates_still_give_a_speed() -> None:
    monitor, _ = make(live=False)
    monitor(progress(0.0, 0))
    monitor(progress(20.0, 40))  # far apart: more than the 5 s window

    assert monitor.current_speed == 2.0


def test_start_resets_previous_run() -> None:
    monitor, _ = make(live=False)
    monitor(progress(0.0, 0))
    monitor(progress(1.0, 50))

    monitor.start(total=10)

    assert monitor.current_speed == 0.0


def test_invalid_total() -> None:
    with pytest.raises(ValueError):
        ProgressMonitor(io.StringIO()).start(total=0)


@pytest.fixture
def console() -> Iterator[tuple[io.StringIO, logging.Logger]]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    log = logging.getLogger("crawler.test_monitor")
    log.setLevel(logging.INFO)
    yield stream, log
    root.removeHandler(handler)
    log.setLevel(logging.NOTSET)


def test_log_record_clears_the_progress_line_first(
    console: tuple[io.StringIO, logging.Logger],
) -> None:
    stream, log = console
    monitor = ProgressMonitor(stream, live=True)
    monitor.start(total=100)

    monitor(progress(0.0, 1))
    log.warning("something happened")
    monitor(progress(1.0, 2))
    monitor.finish()

    out = stream.getvalue()
    frame_end = out.index("ошибок 0") + len("ошибок 0")
    # the log line starts on a cleared row, not glued to the end of the bar
    assert out[frame_end:].startswith(CLEAR_LINE + "something happened\n")


def test_log_guard_is_removed_after_finish(console: tuple[io.StringIO, logging.Logger]) -> None:
    stream, log = console
    monitor = ProgressMonitor(stream, live=True)
    monitor.start(total=100)
    monitor(progress(0.0, 1))
    monitor.finish()
    before = stream.getvalue()

    log.warning("after")

    assert stream.getvalue() == before + "after\n"


def test_plain_mode_does_not_touch_logging(console: tuple[io.StringIO, logging.Logger]) -> None:
    stream, log = console
    monitor = ProgressMonitor(stream, live=False)
    monitor.start(total=100)

    handler = logging.getLogger().handlers[-1]
    assert handler.filters == []
