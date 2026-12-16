"""Unit tests for the stored scoring window (app/domain/window.py, ADR 0005).

The window is a Station's last N observations ordered by REPORT timestamp. The rules:
  * reports may arrive in any order; the window is always sorted by timestamp
  * only the newest N are kept
  * a report older than everything in a FULL window cannot change the score, so it is
    skipped (stored in health_reports by the caller, but no rescore)
"""

from datetime import UTC, datetime, timedelta

from app.domain.scoring import Observation
from app.domain.window import merge_into_window

T0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def at(minute: int) -> Observation:
    return Observation(
        ts=T0 + timedelta(minutes=minute), online=True, latency_ms=100, error_count=0
    )


def minutes(window: list[Observation]) -> list[int]:
    """Readable view of a window: the minute offset of each entry."""
    return [int((o.ts - T0).total_seconds() // 60) for o in window]


def test_new_reports_are_appended_in_timestamp_order():
    result = merge_into_window([at(1), at(2)], [at(3)], size=5)
    assert minutes(result.window) == [1, 2, 3]
    assert result.changed is True


def test_out_of_order_reports_land_in_timestamp_position():
    # A late report from minute 2 arrives after minute 3 was already stored.
    result = merge_into_window([at(1), at(3)], [at(2)], size=5)
    assert minutes(result.window) == [1, 2, 3]


def test_only_the_newest_reports_are_kept():
    result = merge_into_window([at(1), at(2), at(3)], [at(4), at(5)], size=3)
    assert minutes(result.window) == [3, 4, 5]


def test_a_report_older_than_a_full_window_is_skipped():
    # Window is full (size 3) and its oldest entry is minute 5; minute 1 can't change the score.
    result = merge_into_window([at(5), at(6), at(7)], [at(1)], size=3)
    assert minutes(result.window) == [5, 6, 7]
    assert result.changed is False


def test_an_old_report_still_counts_while_the_window_is_not_full():
    result = merge_into_window([at(5), at(6)], [at(1)], size=3)
    assert minutes(result.window) == [1, 5, 6]
    assert result.changed is True


def test_a_backlog_batch_keeps_only_its_newest_reports():
    # A Station flushing 100 buffered reports at once, out of order.
    backlog = [at(m) for m in reversed(range(100))]
    result = merge_into_window([], backlog, size=20)
    assert minutes(result.window) == list(range(80, 100))


def test_a_mixed_batch_is_changed_if_any_report_lands_in_the_window():
    result = merge_into_window([at(5), at(6), at(7)], [at(1), at(8)], size=3)
    assert minutes(result.window) == [6, 7, 8]
    assert result.changed is True


def test_the_input_window_is_not_mutated():
    original = [at(1), at(2)]
    merge_into_window(original, [at(3)], size=2)
    assert minutes(original) == [1, 2]
