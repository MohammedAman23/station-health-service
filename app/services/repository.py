"""The persistence interface the ingest service depends on (a "port").

The ingest logic talks to this Protocol, never to SQLAlchemy directly (ADR 0006). Two
implementations exist:
  * app/db/sql_repository.py   the real one (PostgreSQL in Docker/CI, SQLite locally)
  * tests/unit/fake_repository.py   an in-memory fake holding test data, for fast unit tests

Each method is one specific operation (not a generic "query" method), so the fake stays
trivial and a test can see exactly what persistence the service needs.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from app.domain.reports import HealthReport, QuarantineReason
from app.domain.state import StationState


@dataclass(frozen=True, slots=True)
class QuarantinedItem:
    """A report kept for investigation but never scored (ADR 0004)."""

    station_id: str  # the AUTHENTICATED sender, even when the payload names another Station
    reason: QuarantineReason
    payload: Any  # the raw item as received, so an operator sees exactly what was sent
    detail: str | None
    received_at: datetime


class IngestRepository(Protocol):
    def lock_state(self, station_id: str) -> StationState:
        """Load the Station's state and lock it until the transaction ends.

        The lock serializes concurrent ingests for the SAME Station, so two requests carrying
        the same report cannot both pass the duplicate check. Different Stations never wait
        on each other. Every provisioned Station has a state row (created at provisioning).
        """
        ...

    def find_reports(
        self, station_id: str, timestamps: Collection[datetime]
    ) -> dict[datetime, HealthReport]:
        """Stored reports for this Station at any of these timestamps (duplicate detection)."""
        ...

    def add_reports(self, reports: Sequence[HealthReport], received_at: datetime) -> None: ...

    def add_quarantined(self, items: Sequence[QuarantinedItem]) -> None: ...

    def save_state(self, state: StationState) -> None: ...
