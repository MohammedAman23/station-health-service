"""SQLAlchemy table definitions: the schema agreed in the design interview (R4-Q3).

Four tables:
  stations             the registry: who may report, and which Region they belong to
  health_reports       accepted reports only; the source of truth for history
  station_state        one row per Station, maintained on write; every query reads this
  quarantined_reports  every rejected report from an authenticated Station, with its reason

The same models run on PostgreSQL (Docker, CI, production) and SQLite (fast local tests).
Where the two differ, the difference is handled here and commented.
Migrations in migrations/versions must match these models; a test checks that.
"""

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# JSONB on PostgreSQL (binary, indexable), plain JSON text elsewhere.
JSONType = JSON().with_variant(JSONB(), "postgresql")

# PostgreSQL gets a 64-bit identity; SQLite only auto-increments an INTEGER primary key.
BigIntId = BigInteger().with_variant(Integer(), "sqlite")


class UTCDateTime(TypeDecorator):
    """A timestamp column that only ever holds and returns timezone-aware UTC datetimes.

    PostgreSQL's timestamptz already does this. SQLite has no timezone type and hands back
    naive datetimes, which would break duplicate detection (naive != aware). Normalizing
    here means the rest of the code never has to think about it.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            # Refuse to guess: a naive timestamp here is a bug upstream.
            raise ValueError("naive datetime passed to a UTC column")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        # SQLite returns naive values that we stored as UTC; PostgreSQL returns aware ones.
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class Base(DeclarativeBase):
    pass


class StationRow(Base):
    __tablename__ = "stations"

    station_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    region: Mapped[str] = mapped_column(String(64), nullable=False)
    # SHA-256 hex of the Station Key. The key itself is never stored (ADR 0003).
    # Unique + indexed because authentication looks the Station up BY this hash.
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class HealthReportRow(Base):
    __tablename__ = "health_reports"
    __table_args__ = (
        # CHECK instead of a PostgreSQL ENUM: adding a value later is a one-line migration,
        # and CHECK works on SQLite too.
        CheckConstraint("connectivity_status IN ('online', 'offline')", name="ck_reports_status"),
        CheckConstraint("latency_ms >= 0", name="ck_reports_latency_nonneg"),
        CheckConstraint("error_count >= 0", name="ck_reports_errors_nonneg"),
    )

    # Natural composite key (station_id, ts):
    #  * it IS the idempotency rule: one report per Station per instant (ADR 0004)
    #  * PostgreSQL range partitioning by ts later requires ts to be in the primary key
    #  * it also serves the "this Station's reports by time" lookups, so no extra index
    station_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("stations.station_id"), primary_key=True
    )
    ts: Mapped[datetime] = mapped_column(UTCDateTime, primary_key=True)
    connectivity_status: Mapped[str] = mapped_column(String(16), nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    error_count: Mapped[int] = mapped_column(Integer, nullable=False)
    firmware_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # Server clock at ingest. received_at - ts = ingest lag, an operational metric.
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class StationStateRow(Base):
    __tablename__ = "station_state"
    __table_args__ = (
        # Stale detection: "who has been silent since <cutoff>?"
        Index("ix_station_state_last_seen", "last_seen_at"),
        # Partial index: only Poor Hygiene Stations are in it, so the poor list stays a small
        # index scan even when 99% of a large fleet is healthy.
        Index(
            "ix_station_state_poor",
            "hygiene_score",
            postgresql_where=text("is_poor"),
            sqlite_where=text("is_poor"),
        ),
    )

    station_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("stations.station_id"), primary_key=True
    )
    # The accepted report with the highest REPORT timestamp (never replaced by a late one).
    latest_ts: Mapped[datetime | None] = mapped_column(UTCDateTime)
    latest_status: Mapped[str | None] = mapped_column(String(16))
    latest_latency_ms: Mapped[int | None] = mapped_column(Integer)
    latest_error_count: Mapped[int | None] = mapped_column(Integer)
    # Kept here so "is Poor Hygiene concentrated on one firmware version?" is one GROUP BY.
    latest_firmware: Mapped[str | None] = mapped_column(String(64))
    # Server receive time of the last authenticated request: drives Stale.
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # The scoring window (ADR 0005), oldest first, as compact arrays to keep the row small:
    #   [[iso_timestamp, online, latency_ms, error_count], ...]
    # Named score_window because WINDOW is a reserved word in SQL.
    score_window: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    # Unrounded score and its breakdown; all NULL until the first accepted report.
    hygiene_score: Mapped[float | None] = mapped_column(Float)
    availability: Mapped[float | None] = mapped_column(Float)
    latency_factor: Mapped[float | None] = mapped_column(Float)
    error_factor: Mapped[float | None] = mapped_column(Float)
    avg_latency_ms: Mapped[float | None] = mapped_column(Float)
    is_poor: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class QuarantinedReportRow(Base):
    __tablename__ = "quarantined_reports"
    __table_args__ = (
        CheckConstraint(
            "reason IN ('duplicate', 'conflicting_duplicate', 'invalid', 'future_timestamp',"
            " 'implausible_timestamp', 'station_mismatch')",
            name="ck_quarantine_reason",
        ),
        # Serves "this Station's recent rejects" and the fleet's top offenders in a window.
        Index("ix_quarantine_station_received", "station_id", "received_at"),
    )

    id: Mapped[int] = mapped_column(BigIntId, primary_key=True, autoincrement=True)
    # The authenticated sender (even for a station_mismatch report naming someone else).
    station_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("stations.station_id"), nullable=False
    )
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    # Raw item exactly as received. A JSON null payload is stored as JSON null, not SQL NULL.
    payload: Mapped[object] = mapped_column(JSONType, nullable=False)
    detail: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
