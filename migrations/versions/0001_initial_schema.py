"""Initial schema: stations, health_reports, station_state, quarantined_reports.

Mirrors app/db/models.py (tests/integration/test_migrations.py fails if they drift apart).
See the comments in models.py for why each key, index and constraint exists.

Revision ID: 0001
Revises:
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.db.models import BigIntId, JSONType, UTCDateTime

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "stations",
        sa.Column("station_id", sa.String(64), primary_key=True),
        sa.Column("region", sa.String(64), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", UTCDateTime(), nullable=False),
    )

    op.create_table(
        "health_reports",
        sa.Column(
            "station_id", sa.String(64), sa.ForeignKey("stations.station_id"), primary_key=True
        ),
        sa.Column("ts", UTCDateTime(), primary_key=True),
        sa.Column("connectivity_status", sa.String(16), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("error_count", sa.Integer(), nullable=False),
        sa.Column("firmware_version", sa.String(64), nullable=False),
        sa.Column("received_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "connectivity_status IN ('online', 'offline')", name="ck_reports_status"
        ),
        sa.CheckConstraint("latency_ms >= 0", name="ck_reports_latency_nonneg"),
        sa.CheckConstraint("error_count >= 0", name="ck_reports_errors_nonneg"),
    )

    op.create_table(
        "station_state",
        sa.Column(
            "station_id", sa.String(64), sa.ForeignKey("stations.station_id"), primary_key=True
        ),
        sa.Column("latest_ts", UTCDateTime(), nullable=True),
        sa.Column("latest_status", sa.String(16), nullable=True),
        sa.Column("latest_latency_ms", sa.Integer(), nullable=True),
        sa.Column("latest_error_count", sa.Integer(), nullable=True),
        sa.Column("latest_firmware", sa.String(64), nullable=True),
        sa.Column("last_seen_at", UTCDateTime(), nullable=True),
        sa.Column("score_window", JSONType, nullable=False),
        sa.Column("hygiene_score", sa.Float(), nullable=True),
        sa.Column("availability", sa.Float(), nullable=True),
        sa.Column("latency_factor", sa.Float(), nullable=True),
        sa.Column("error_factor", sa.Float(), nullable=True),
        sa.Column("avg_latency_ms", sa.Float(), nullable=True),
        sa.Column("is_poor", sa.Boolean(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
    )
    op.create_index("ix_station_state_last_seen", "station_state", ["last_seen_at"])
    op.create_index(
        "ix_station_state_poor",
        "station_state",
        ["hygiene_score"],
        postgresql_where=sa.text("is_poor"),
        sqlite_where=sa.text("is_poor"),
    )

    op.create_table(
        "quarantined_reports",
        sa.Column("id", BigIntId, primary_key=True, autoincrement=True),
        sa.Column(
            "station_id", sa.String(64), sa.ForeignKey("stations.station_id"), nullable=False
        ),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("payload", JSONType, nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("received_at", UTCDateTime(), nullable=False),
        sa.CheckConstraint(
            "reason IN ('duplicate', 'conflicting_duplicate', 'invalid', 'future_timestamp',"
            " 'implausible_timestamp', 'station_mismatch')",
            name="ck_quarantine_reason",
        ),
    )
    op.create_index(
        "ix_quarantine_station_received", "quarantined_reports", ["station_id", "received_at"]
    )


def downgrade() -> None:
    # Children first, so foreign keys never block the drop.
    op.drop_table("quarantined_reports")
    op.drop_table("station_state")
    op.drop_table("health_reports")
    op.drop_table("stations")
