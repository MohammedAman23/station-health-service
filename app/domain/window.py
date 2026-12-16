"""A Station's scoring window: its last N observations, ordered by report timestamp.

Why it exists (ADR 0005): keeping the window on the Station's state row means an ingest
never has to read the history table to rescore. Each write is one insert plus one
single-row update, however many millions of reports the history holds.

health_reports remains the source of truth; db/rebuild.py can regenerate any window from it.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from app.domain.scoring import Observation


@dataclass(frozen=True, slots=True)
class MergeResult:
    window: list[Observation]  # the new window, oldest first
    changed: bool  # False means the score cannot have changed, so callers can skip rescoring


def merge_into_window(
    window: Sequence[Observation], new: Iterable[Observation], size: int
) -> MergeResult:
    """Merge newly accepted observations into a window and keep only the newest `size`.

    Ordering is by REPORT timestamp, not arrival order, so late and out-of-order reports
    end up where they belong and the result is the same whatever order reports arrive in.

    The caller guarantees no two observations share a timestamp (duplicates are filtered
    out before this point, ADR 0004), so the sort is unambiguous.

    A whole batch is merged in one call, so a 500-report backlog flush is sorted and
    trimmed once instead of 500 times.
    """
    # Sorting at most size + batch items is trivial, and simpler than a manual insertion.
    merged = sorted([*window, *new], key=lambda o: o.ts)
    trimmed = merged[-size:] if size > 0 else []
    # If every new report was older than a full window, it fell off the front and the
    # window is unchanged: the score cannot have changed (the "skip old" rule).
    return MergeResult(window=trimmed, changed=trimmed != list(window))
