"""In-memory fake of IngestRepository, holding test data in plain dicts and lists.

Unit tests of the ingest service use this instead of a database (agreed instead of mocking
the SQLAlchemy session, see docs/AI_USAGE_LOG.md). It behaves like the real repository
from the service's point of view, so tests check outcomes ("the report is stored",
"the state has a score"), not which SQL ran.

The real repository's SQL is covered separately by the integration tests.
"""

from collections.abc import Collection, Sequence
from copy import deepcopy
from datetime import datetime

from app.domain.reports import HealthReport
from app.domain.state import StationState
from app.services.repository import QuarantinedItem


class FakeRepository:
    def __init__(self, station_ids: Collection[str] = ("ST-1",)):
        # Provisioned Stations start with an empty state row, as in the real schema.
        self.states: dict[str, StationState] = {sid: StationState(sid) for sid in station_ids}
        # (station_id, timestamp) -> report, like the table's primary key.
        self.reports: dict[tuple[str, datetime], HealthReport] = {}
        self.received_at: dict[tuple[str, datetime], datetime] = {}
        self.quarantined: list[QuarantinedItem] = []

    # --- IngestRepository ------------------------------------------------------------------

    def lock_state(self, station_id: str) -> StationState:
        # deepcopy: the service must call save_state for changes to stick, as with a real DB.
        return deepcopy(self.states[station_id])

    def find_reports(
        self, station_id: str, timestamps: Collection[datetime]
    ) -> dict[datetime, HealthReport]:
        return {
            ts: self.reports[(station_id, ts)]
            for ts in timestamps
            if (station_id, ts) in self.reports
        }

    def add_reports(self, reports: Sequence[HealthReport], received_at: datetime) -> None:
        for r in reports:
            key = (r.station_id, r.timestamp)
            # Mirror the primary-key constraint: the service must never insert a duplicate.
            assert key not in self.reports, f"duplicate insert for {key}"
            self.reports[key] = r
            self.received_at[key] = received_at

    def add_quarantined(self, items: Sequence[QuarantinedItem]) -> None:
        self.quarantined.extend(items)

    def save_state(self, state: StationState) -> None:
        self.states[state.station_id] = deepcopy(state)

    # --- Test helpers ----------------------------------------------------------------------

    def reasons(self) -> list[str]:
        return [q.reason.value for q in self.quarantined]
