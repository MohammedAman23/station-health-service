"""Read side: station health, the Poor Hygiene list and fleet metrics.

Every query here reads station_state (one row per Station), never the report history. That
is the payoff of scoring on write (ADR 0005): reads cost the same however much history
exists, and at scale they can be pointed at a read replica (ADR 0006).

The response models are defined here, next to the queries that fill them, and the API uses
them directly as its response schemas (they appear in the OpenAPI spec).
"""

import base64
import json
from datetime import datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import and_, case, func, or_, select, tuple_
from sqlalchemy.orm import Session

from app.db.models import QuarantinedReportRow, StationRow, StationStateRow

# Display precision (design decision R4-Q4): scores to 2 decimals, factors to 4.
# Classification always uses the stored, unrounded value.
SCORE_DP = 2
FACTOR_DP = 4


def _r(value: float | None, dp: int) -> float | None:
    return None if value is None else round(value, dp)


# --- Response models -------------------------------------------------------------------------


class LatestReport(BaseModel):
    timestamp: datetime
    connectivity_status: str
    latency_ms: int
    error_count: int
    firmware_version: str


class Hygiene(BaseModel):
    score: float
    is_poor: bool
    # The breakdown, so an operator can see WHY a Station is poor without reading code.
    availability: float
    latency_factor: float
    error_factor: float
    avg_latency_ms: float | None
    reports_in_window: int


class StationHealth(BaseModel):
    station_id: str
    region: str
    provisioned_at: datetime
    last_seen_at: datetime | None
    is_stale: bool
    latest_report: LatestReport | None
    hygiene: Hygiene | None  # None until the first accepted report
    # Anomaly signal (R2-Q11): this Station's quarantined reports by reason, recent window.
    quarantined_recent: dict[str, int]
    quarantine_window_hours: int


class PoorStation(BaseModel):
    station_id: str
    region: str
    reasons: list[str]  # "stale" and/or "low_score"
    hygiene_score: float | None
    last_seen_at: datetime | None
    latest_report_at: datetime | None


class PoorStationsPage(BaseModel):
    items: list[PoorStation]
    # Opaque keyset cursor for the next page; None on the last page.
    next_cursor: str | None


class GroupMetrics(BaseModel):
    region: str  # "all" for the fleet-wide row
    station_count: int
    poor_count: int  # low score OR stale
    stale_count: int
    # Averages over Stations that have a score. avg_latency_ms is an average of each
    # Station's window average: every Station counts equally (documented trade-off, R3-Q3).
    avg_hygiene_score: float | None
    avg_latency_ms: float | None


class QuarantineOffender(BaseModel):
    station_id: str
    quarantined: int


class FleetMetrics(BaseModel):
    generated_at: datetime
    overall: GroupMetrics
    regions: list[GroupMetrics]
    top_quarantined: list[QuarantineOffender]
    quarantine_window_hours: int


# --- Shared SQL expressions ------------------------------------------------------------------


def _stale_expr(cutoff: datetime):
    """True when we have not heard from the Station since `cutoff`.

    A Station that never reported counts from its provisioning time, so a charger that was
    installed but never came online also shows up as Stale (a blind spot otherwise).
    """
    return func.coalesce(StationStateRow.last_seen_at, StationRow.created_at) < cutoff


# --- Queries ---------------------------------------------------------------------------------


def station_health(
    session: Session, station_id: str, now: datetime, stale_after: timedelta, anomaly_hours: int
) -> StationHealth | None:
    row = session.execute(
        select(StationStateRow, StationRow)
        .join(StationRow, StationRow.station_id == StationStateRow.station_id)
        .where(StationStateRow.station_id == station_id)
    ).one_or_none()
    if row is None:
        return None
    state, station = row

    since = now - timedelta(hours=anomaly_hours)
    counts = dict(
        session.execute(
            select(QuarantinedReportRow.reason, func.count())
            .where(
                QuarantinedReportRow.station_id == station_id,
                QuarantinedReportRow.received_at >= since,
            )
            .group_by(QuarantinedReportRow.reason)
        ).all()
    )

    last_heard = state.last_seen_at or station.created_at
    latest = None
    if state.latest_ts is not None:
        latest = LatestReport(
            timestamp=state.latest_ts,
            connectivity_status=state.latest_status,
            latency_ms=state.latest_latency_ms,
            error_count=state.latest_error_count,
            firmware_version=state.latest_firmware,
        )
    hygiene = None
    if state.hygiene_score is not None:
        hygiene = Hygiene(
            score=_r(state.hygiene_score, SCORE_DP),
            is_poor=state.is_poor,
            availability=_r(state.availability, FACTOR_DP),
            latency_factor=_r(state.latency_factor, FACTOR_DP),
            error_factor=_r(state.error_factor, FACTOR_DP),
            avg_latency_ms=_r(state.avg_latency_ms, SCORE_DP),
            reports_in_window=len(state.score_window or []),
        )

    return StationHealth(
        station_id=station.station_id,
        region=station.region,
        provisioned_at=station.created_at,
        last_seen_at=state.last_seen_at,
        is_stale=last_heard < now - stale_after,
        latest_report=latest,
        hygiene=hygiene,
        quarantined_recent=counts,
        quarantine_window_hours=anomaly_hours,
    )


def _encode_cursor(key: tuple) -> str:
    return base64.urlsafe_b64encode(json.dumps(list(key)).encode()).decode()


def decode_cursor(cursor: str) -> tuple[int, float, str]:
    """Raises ValueError for anything that is not a cursor we issued (API returns 422)."""
    try:
        rank, score_key, station_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return int(rank), float(score_key), str(station_id)
    except Exception as exc:  # any decoding problem means a bad cursor
        raise ValueError("invalid cursor") from exc


def poor_stations(
    session: Session,
    now: datetime,
    stale_after: timedelta,
    limit: int,
    cursor: str | None = None,
) -> PoorStationsPage:
    """Stations that are Stale or below the threshold: Stale first, then worst score first.

    Keyset pagination (R5-Q1): each page continues strictly after the last row of the previous
    one by its sort key, so pages stay fast at any depth and never repeat or skip a Station
    whose sort key did not change. A Station whose score or Stale status changes between page
    requests can move to another page; with OFFSET, every such move shifts all later rows.
    """
    stale = _stale_expr(now - stale_after)
    rank = case((stale, 0), else_=1)  # Stale Stations first: they are the blind spots
    score_key = func.coalesce(StationStateRow.hygiene_score, -1.0)  # no score sorts first

    stmt = (
        select(
            StationStateRow.station_id,
            StationRow.region,
            StationStateRow.hygiene_score,
            StationStateRow.is_poor,
            StationStateRow.last_seen_at,
            StationStateRow.latest_ts,
            stale.label("is_stale"),
            rank.label("rank"),
            score_key.label("score_key"),
        )
        .join(StationRow, StationRow.station_id == StationStateRow.station_id)
        .where(or_(StationStateRow.is_poor, stale))
    )
    if cursor is not None:
        after = decode_cursor(cursor)
        # Row-value comparison: (rank, score, id) > (cursor values). PostgreSQL and SQLite
        # both support it, and it expresses "strictly after" with no edge cases.
        stmt = stmt.where(tuple_(rank, score_key, StationStateRow.station_id) > tuple_(*after))
    stmt = stmt.order_by(rank, score_key, StationStateRow.station_id).limit(limit + 1)

    rows = session.execute(stmt).all()
    has_more = len(rows) > limit  # fetched one extra row only to learn whether to send a cursor
    rows = rows[:limit]

    items = []
    for r in rows:
        reasons = []
        if r.is_stale:
            reasons.append("stale")
        if r.is_poor:
            reasons.append("low_score")
        items.append(
            PoorStation(
                station_id=r.station_id,
                region=r.region,
                reasons=reasons,
                hygiene_score=_r(r.hygiene_score, SCORE_DP),
                last_seen_at=r.last_seen_at,
                latest_report_at=r.latest_ts,
            )
        )

    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        next_cursor = _encode_cursor((last.rank, last.score_key, last.station_id))
    return PoorStationsPage(items=items, next_cursor=next_cursor)


def fleet_metrics(
    session: Session, now: datetime, stale_after: timedelta, anomaly_hours: int
) -> FleetMetrics:
    """Fleet-wide and per-Region aggregates, from station_state only (at most one row per
    Station, so this is a cheap GROUP BY even at 100K Stations)."""
    stale = _stale_expr(now - stale_after)
    poor = or_(StationStateRow.is_poor, stale)

    columns = (
        func.count().label("station_count"),
        func.coalesce(func.sum(case((poor, 1), else_=0)), 0).label("poor_count"),
        func.coalesce(func.sum(case((stale, 1), else_=0)), 0).label("stale_count"),
        func.avg(StationStateRow.hygiene_score).label("avg_hygiene_score"),
        func.avg(StationStateRow.avg_latency_ms).label("avg_latency_ms"),
    )
    base = (
        select(*columns)
        .select_from(StationStateRow)
        .join(StationRow, StationRow.station_id == StationStateRow.station_id)
    )

    def to_metrics(region: str, r) -> GroupMetrics:
        return GroupMetrics(
            region=region,
            station_count=r.station_count,
            poor_count=r.poor_count,
            stale_count=r.stale_count,
            avg_hygiene_score=_r(r.avg_hygiene_score, SCORE_DP),
            avg_latency_ms=_r(r.avg_latency_ms, SCORE_DP),
        )

    # The overall row is its own query, not an average of the regional averages (which
    # would weight a 10-station Region the same as a 10,000-station one).
    overall = to_metrics("all", session.execute(base).one())
    regions = [
        to_metrics(r.region, r)
        for r in session.execute(
            base.add_columns(StationRow.region)
            .group_by(StationRow.region)
            .order_by(StationRow.region)
        ).all()
    ]

    since = now - timedelta(hours=anomaly_hours)
    offenders = session.execute(
        select(QuarantinedReportRow.station_id, func.count().label("n"))
        .where(and_(QuarantinedReportRow.received_at >= since))
        .group_by(QuarantinedReportRow.station_id)
        .order_by(func.count().desc(), QuarantinedReportRow.station_id)
        .limit(5)
    ).all()

    return FleetMetrics(
        generated_at=now,
        overall=overall,
        regions=regions,
        top_quarantined=[QuarantineOffender(station_id=s, quarantined=n) for s, n in offenders],
        quarantine_window_hours=anomaly_hours,
    )
