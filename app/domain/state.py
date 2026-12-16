"""A Station's current state: the read model behind the status, poor-list and metrics APIs.

One StationState per Station, updated on every ingest (ADR 0005). Queries read this,
never the report history, which is what keeps them cheap at 100K+ Stations.
"""

from dataclasses import dataclass, field
from datetime import datetime

from app.domain.reports import HealthReport
from app.domain.scoring import Observation, ScoreBreakdown


@dataclass
class StationState:
    station_id: str
    # The scoring window: last N observations, oldest first.
    window: list[Observation] = field(default_factory=list)
    # The accepted report with the highest REPORT timestamp. A late report never replaces it.
    latest: HealthReport | None = None
    # Server receive time of the last authenticated request. Drives Stale detection, because
    # "have we heard from it?" is about our clock, not the Station's (which can be wrong).
    last_seen_at: datetime | None = None
    # None until the Station has at least one accepted report.
    breakdown: ScoreBreakdown | None = None
