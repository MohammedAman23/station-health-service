"""The ingest use case: the single seam every Health Report goes through.

    ingest(repo, station_id, items, now, ...) -> IngestResult

The HTTP endpoints call it today. At 100K+ Stations an SQS consumer calls the same function
with a batch it pulled from the queue (ADR 0001), so this file contains no HTTP concepts.

Per call, for one authenticated Station:
  1. lock the Station's state row (serializes concurrent ingests for this Station only)
  2. classify each raw item: invalid -> station mismatch -> future -> implausible -> duplicate
  3. store accepted reports and quarantine everything else, with a reason (ADR 0004)
  4. merge accepted reports into the stored window and rescore once (ADR 0005)
  5. update last_seen_at to server time, even if every item was rejected
The caller owns the transaction: all of this commits or rolls back together.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from app.domain.reports import HealthReport, QuarantineReason
from app.domain.scoring import ScoringConfig, score_window
from app.domain.window import merge_into_window
from app.services.repository import IngestRepository, QuarantinedItem


@dataclass(frozen=True, slots=True)
class ItemOutcome:
    """What happened to one item of the request, by its position in the request."""

    index: int
    reason: QuarantineReason | None  # None means accepted
    detail: str | None = None


@dataclass
class IngestResult:
    outcomes: list[ItemOutcome] = field(default_factory=list)

    @property
    def accepted(self) -> int:
        return sum(1 for o in self.outcomes if o.reason is None)

    @property
    def rejected(self) -> dict[str, int]:
        """A count for EVERY reason (zeros included), so clients get a stable shape."""
        counts = {reason.value: 0 for reason in QuarantineReason}
        for o in self.outcomes:
            if o.reason is not None:
                counts[o.reason.value] += 1
        return counts

    @property
    def errors(self) -> list[ItemOutcome]:
        """Rejections the client should act on. Exact duplicates are left out: a retry of
        something we already have is a success, not an error."""
        return [
            o
            for o in self.outcomes
            if o.reason is not None and o.reason is not QuarantineReason.DUPLICATE
        ]


def _describe(error: ValidationError) -> str:
    """Pydantic's errors as one short line: 'latency_ms: Input should be ... ; ...'."""
    parts = []
    for e in error.errors():
        location = ".".join(str(p) for p in e["loc"]) or "report"
        parts.append(f"{location}: {e['msg']}")
    return "; ".join(parts)


def ingest(
    repo: IngestRepository,
    *,
    station_id: str,
    items: Sequence[Any],
    now: datetime,
    scoring: ScoringConfig,
    timestamp_floor: datetime,
) -> IngestResult:
    """Ingest raw report items (already-parsed JSON) sent by an authenticated Station.

    `now` is passed in rather than read from the clock so tests can control time and every
    item in a batch is judged against the same instant.
    """
    # Step 1: lock first, so the duplicate check below cannot race another request.
    state = repo.lock_state(station_id)

    result = IngestResult()
    quarantine: list[QuarantinedItem] = []
    # Candidates that passed every rule so far, keyed by timestamp: catches in-batch duplicates.
    candidates: dict[datetime, tuple[int, HealthReport]] = {}
    # Raw payloads for candidates, in case the duplicate check quarantines them later.
    raw_by_index: dict[int, Any] = {}

    def reject(index: int, raw: Any, reason: QuarantineReason, detail: str | None) -> None:
        result.outcomes.append(ItemOutcome(index, reason, detail))
        quarantine.append(QuarantinedItem(station_id, reason, raw, detail, now))

    # Step 2a: the rules that need only the item itself and the clock.
    for index, raw in enumerate(items):
        try:
            report = HealthReport.model_validate(raw)
        except ValidationError as exc:
            reject(index, raw, QuarantineReason.INVALID, _describe(exc))
            continue

        if report.station_id != station_id:
            # A key may only report for its own Station (ADR 0003).
            reject(
                index,
                raw,
                QuarantineReason.STATION_MISMATCH,
                f"key belongs to {station_id}, report is for {report.station_id}",
            )
        elif report.timestamp > now:
            # Strict: no clock-skew tolerance. NTP is an operational dependency (ADR 0004).
            reject(
                index,
                raw,
                QuarantineReason.FUTURE_TIMESTAMP,
                f"timestamp is after server time {now.isoformat()}",
            )
        elif report.timestamp < timestamp_floor:
            reject(
                index,
                raw,
                QuarantineReason.IMPLAUSIBLE_TIMESTAMP,
                f"timestamp is before {timestamp_floor.isoformat()}",
            )
        elif report.timestamp in candidates:
            # Same instant twice in one request: the first one in the request wins.
            first = candidates[report.timestamp][1]
            reason = (
                QuarantineReason.DUPLICATE
                if report == first
                else QuarantineReason.CONFLICTING_DUPLICATE
            )
            reject(
                index,
                raw,
                reason,
                None
                if reason is QuarantineReason.DUPLICATE
                else "differs from an earlier report in this request",
            )
        else:
            candidates[report.timestamp] = (index, report)
            raw_by_index[index] = raw

    # Step 2b: duplicates of already-stored reports, found with ONE lookup for the batch.
    stored = repo.find_reports(station_id, candidates.keys()) if candidates else {}
    accepted: list[HealthReport] = []
    for ts, (index, report) in candidates.items():
        existing = stored.get(ts)
        if existing is None:
            accepted.append(report)
            result.outcomes.append(ItemOutcome(index, None))
        elif existing == report:
            reject(index, raw_by_index[index], QuarantineReason.DUPLICATE, None)
        else:
            # First write wins: the stored report stays, this one goes to quarantine (409).
            reject(
                index,
                raw_by_index[index],
                QuarantineReason.CONFLICTING_DUPLICATE,
                "differs from the stored report with the same timestamp",
            )

    # Report outcomes in request order, whatever order the checks above produced them in.
    result.outcomes.sort(key=lambda o: o.index)

    # Step 3: persist.
    if accepted:
        repo.add_reports(accepted, received_at=now)
    if quarantine:
        repo.add_quarantined(quarantine)

    # Step 4: rescore once for the whole batch, and only if the window actually changed.
    if accepted:
        merge = merge_into_window(
            state.window, (r.observation() for r in accepted), scoring.window_size
        )
        if merge.changed:
            state.window = merge.window
            state.breakdown = score_window(state.window, scoring)
        newest = max(accepted, key=lambda r: r.timestamp)
        if state.latest is None or newest.timestamp > state.latest.timestamp:
            state.latest = newest

    # Step 5: any authenticated request proves the Station is alive (drives Stale detection).
    state.last_seen_at = now
    repo.save_state(state)
    return result
