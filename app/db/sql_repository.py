"""SQL implementation of the IngestRepository port (app/services/repository.py).

Translates between domain objects (HealthReport, StationState) and table rows. It never
commits: the request's transaction is owned by the caller (app/api/deps.py), so a report,
its quarantine rows and the Station's new state are saved together or not at all.

Per ingest this issues a fixed number of statements, whatever the history size (ADR 0005):
  SELECT ... FOR UPDATE   station_state (one row)
  SELECT                  health_reports WHERE ts IN (...)   (duplicate check, primary key)
  INSERT (executemany)    health_reports, quarantined_reports
  UPDATE                  station_state (one row)
"""

from collections.abc import Collection, Sequence
from datetime import datetime

from sqlalchemy import insert, select, update
from sqlalchemy.orm import Session

from app.db.models import HealthReportRow, QuarantinedReportRow, StationStateRow
from app.domain.reports import HealthReport
from app.domain.scoring import Observation, ScoreBreakdown
from app.domain.state import StationState

# --- Row <-> domain mapping (also used by rebuild and queries) -------------------------------


def window_to_json(window: Sequence[Observation]) -> list[list]:
    """Compact form for the score_window column: [[iso_ts, online, latency, errors], ...]."""
    return [[o.ts.isoformat(), o.online, o.latency_ms, o.error_count] for o in window]


def window_from_json(data: Sequence[Sequence]) -> list[Observation]:
    return [
        Observation(ts=datetime.fromisoformat(ts), online=online, latency_ms=lat, error_count=err)
        for ts, online, lat, err in data
    ]


def report_from_row(row: HealthReportRow) -> HealthReport:
    # model_validate re-checks the stored values; cheap, and catches corrupted rows early.
    return HealthReport.model_validate(
        {
            "station_id": row.station_id,
            "timestamp": row.ts,
            "connectivity_status": row.connectivity_status,
            "latency_ms": row.latency_ms,
            "error_count": row.error_count,
            "firmware_version": row.firmware_version,
        }
    )


def state_from_row(row: StationStateRow) -> StationState:
    latest = None
    if row.latest_ts is not None:
        latest = HealthReport.model_validate(
            {
                "station_id": row.station_id,
                "timestamp": row.latest_ts,
                "connectivity_status": row.latest_status,
                "latency_ms": row.latest_latency_ms,
                "error_count": row.latest_error_count,
                "firmware_version": row.latest_firmware,
            }
        )
    breakdown = None
    if row.hygiene_score is not None:
        breakdown = ScoreBreakdown(
            score=row.hygiene_score,
            availability=row.availability,
            latency_factor=row.latency_factor,
            error_factor=row.error_factor,
            avg_latency_ms=row.avg_latency_ms,
            is_poor=row.is_poor,
        )
    return StationState(
        station_id=row.station_id,
        window=window_from_json(row.score_window or []),
        latest=latest,
        last_seen_at=row.last_seen_at,
        breakdown=breakdown,
    )


def state_to_values(state: StationState, now: datetime) -> dict:
    """Column values for an UPDATE of station_state."""
    latest, b = state.latest, state.breakdown
    return {
        "latest_ts": latest.timestamp if latest else None,
        "latest_status": latest.connectivity_status if latest else None,
        "latest_latency_ms": latest.latency_ms if latest else None,
        "latest_error_count": latest.error_count if latest else None,
        "latest_firmware": latest.firmware_version if latest else None,
        "last_seen_at": state.last_seen_at,
        "score_window": window_to_json(state.window),
        "hygiene_score": b.score if b else None,
        "availability": b.availability if b else None,
        "latency_factor": b.latency_factor if b else None,
        "error_factor": b.error_factor if b else None,
        "avg_latency_ms": b.avg_latency_ms if b else None,
        "is_poor": b.is_poor if b else False,
        "updated_at": now,
    }


# --- The repository -------------------------------------------------------------------------


class SqlIngestRepository:
    def __init__(self, session: Session, now: datetime):
        self.session = session
        self.now = now  # stamps station_state.updated_at

    def lock_state(self, station_id: str) -> StationState:
        # FOR UPDATE takes a row lock on PostgreSQL until commit. SQLite has no row locks and
        # ignores it, which is fine because SQLite allows only one writer at a time anyway.
        row = self.session.execute(
            select(StationStateRow)
            .where(StationStateRow.station_id == station_id)
            .with_for_update()
        ).scalar_one()  # raises if missing: every provisioned Station has a state row
        return state_from_row(row)

    def find_reports(
        self, station_id: str, timestamps: Collection[datetime]
    ) -> dict[datetime, HealthReport]:
        rows = self.session.execute(
            select(HealthReportRow).where(
                HealthReportRow.station_id == station_id,
                HealthReportRow.ts.in_(list(timestamps)),
            )
        ).scalars()
        return {row.ts: report_from_row(row) for row in rows}

    def add_reports(self, reports: Sequence[HealthReport], received_at: datetime) -> None:
        # One executemany INSERT for the whole batch, not one round trip per report.
        self.session.execute(
            insert(HealthReportRow),
            [
                {
                    "station_id": r.station_id,
                    "ts": r.timestamp,
                    "connectivity_status": r.connectivity_status,
                    "latency_ms": r.latency_ms,
                    "error_count": r.error_count,
                    "firmware_version": r.firmware_version,
                    "received_at": received_at,
                }
                for r in reports
            ],
        )

    def add_quarantined(self, items) -> None:
        self.session.execute(
            insert(QuarantinedReportRow),
            [
                {
                    "station_id": q.station_id,
                    "reason": q.reason.value,
                    "payload": q.payload,
                    "detail": q.detail,
                    "received_at": q.received_at,
                }
                for q in items
            ],
        )

    def save_state(self, state: StationState) -> None:
        self.session.execute(
            update(StationStateRow)
            .where(StationStateRow.station_id == state.station_id)
            .values(**state_to_values(state, self.now))
        )
