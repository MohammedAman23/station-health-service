"""Rebuild a Station's state from its report history (the safety net for ADR 0005).

station_state is a cache maintained on write, and health_reports is the source of truth.
This function recomputes the cache from the truth. It is used:
  * after a formula or window-size change, to rescore the fleet
  * after a bug fix in scoring, or a suspected drift
  * by the parity test, which proves the incremental path and the rebuild agree
"""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.models import HealthReportRow, StationStateRow
from app.db.sql_repository import report_from_row, state_from_row, state_to_values
from app.domain.scoring import ScoringConfig, score_window


def rebuild_state(session: Session, station_id: str, scoring: ScoringConfig, now: datetime):
    """Recompute and save one Station's window, score and latest report. Returns the state."""
    row = session.execute(
        select(StationStateRow).where(StationStateRow.station_id == station_id).with_for_update()
    ).scalar_one()
    state = state_from_row(row)  # keeps last_seen_at: it isn't derivable from reports

    # The newest N reports by REPORT timestamp: the primary key (station_id, ts) serves this.
    newest = (
        session.execute(
            select(HealthReportRow)
            .where(HealthReportRow.station_id == station_id)
            .order_by(HealthReportRow.ts.desc())
            .limit(scoring.window_size)
        )
        .scalars()
        .all()
    )

    reports = [report_from_row(r) for r in reversed(newest)]  # oldest first, like the window
    state.window = [r.observation() for r in reports]
    state.breakdown = score_window(state.window, scoring) if state.window else None
    state.latest = reports[-1] if reports else None

    session.execute(
        update(StationStateRow)
        .where(StationStateRow.station_id == station_id)
        .values(**state_to_values(state, now))
    )
    return state
