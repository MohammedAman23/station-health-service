"""Service configuration, read from environment variables (12-factor style).

Every tunable in the service lives here, so the formula weights, thresholds and database
settings can be changed per environment without a code change. Invalid combinations fail
at startup (ADR 0006: "invalid config stops startup"), never on the first request.

Example: POOR_THRESHOLD=55 WEIGHT_LATENCY=0.4 ... uvicorn app.main:app
"""

from datetime import UTC, datetime
from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.scoring import ScoringConfig


class Settings(BaseSettings):
    # Reads from the process environment and, for local runs, an optional .env file.
    # Variable names are case-insensitive: DATABASE_URL and database_url both work.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Database --------------------------------------------------------------------------
    # SQLAlchemy URL. Docker/CI use PostgreSQL; a SQLite URL works for quick local runs.
    database_url: str = "sqlite:///./station_health.db"
    # Connection pool sizing (ignored for SQLite). pool_size is the steady number of open
    # connections per process; max_overflow allows short bursts above it.
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    # How long a request waits for a free pooled connection before failing fast.
    db_pool_timeout_seconds: int = Field(default=30, ge=1)
    # Recycle connections periodically so idle ones killed by a proxy/LB are not reused.
    db_pool_recycle_seconds: int = Field(default=1800, ge=60)
    # PostgreSQL statement_timeout: a runaway query is cancelled instead of holding locks.
    db_statement_timeout_ms: int = Field(default=5000, ge=100)
    # Log every SQL statement (debugging only, very noisy).
    db_echo: bool = False

    # --- Hygiene Score formula (see ADR 0005 and the design doc for the defense) ------------
    score_window_size: int = Field(default=20, ge=1, le=500)
    weight_availability: float = Field(default=0.5, ge=0, le=1)
    weight_latency: float = Field(default=0.3, ge=0, le=1)
    weight_errors: float = Field(default=0.2, ge=0, le=1)
    latency_good_ms: int = Field(default=200, ge=0)
    latency_bad_ms: int = Field(default=1000, ge=1)
    errors_bad: int = Field(default=10, ge=1)
    poor_threshold: float = Field(default=60.0, ge=0, le=100)

    # --- Ingest rules ----------------------------------------------------------------------
    # A Station silent for longer than this is Stale (measured by server receive time).
    stale_after_seconds: int = Field(default=900, ge=1)
    # Reports older than this are quarantined as implausible (e.g. a clock reset to 1970).
    timestamp_floor: datetime = datetime(2020, 1, 1, tzinfo=UTC)
    # Maximum reports per batch request, and the request body cap that goes with it.
    batch_max: int = Field(default=500, ge=1)
    max_body_bytes: int = Field(default=1_000_000, ge=1024)
    # How far back the "quarantined in the last N hours" counts look.
    anomaly_window_hours: int = Field(default=24, ge=1)

    # --- Security --------------------------------------------------------------------------
    # Protects POST /stations (provisioning). Required: there is no default, so the service
    # refuses to start without one. Minimum length stops "admin"/"test" style keys.
    admin_api_key: str = Field(min_length=16)

    @model_validator(mode="after")
    def _check_consistency(self) -> "Settings":
        """Reject settings that parse individually but make no sense together."""
        total = self.weight_availability + self.weight_latency + self.weight_errors
        # Weights must sum to 1 so the score stays on a 0-100 scale. A small tolerance
        # absorbs float noise from values like 0.1 + 0.2.
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"score weights must sum to 1.0, got {total}")
        if self.latency_good_ms >= self.latency_bad_ms:
            raise ValueError("LATENCY_GOOD_MS must be below LATENCY_BAD_MS")
        if self.timestamp_floor.tzinfo is None:
            raise ValueError("TIMESTAMP_FLOOR must include a timezone, e.g. 2020-01-01T00:00Z")
        return self

    def scoring(self) -> ScoringConfig:
        """The subset the pure scoring function needs, so the domain never imports settings."""
        return ScoringConfig(
            window_size=self.score_window_size,
            weight_availability=self.weight_availability,
            weight_latency=self.weight_latency,
            weight_errors=self.weight_errors,
            latency_good_ms=self.latency_good_ms,
            latency_bad_ms=self.latency_bad_ms,
            errors_bad=self.errors_bad,
            poor_threshold=self.poor_threshold,
        )


@lru_cache
def get_settings() -> Settings:
    """Settings are read once per process; tests build their own Settings instead."""
    return Settings()  # type: ignore[call-arg]  # values come from the environment


class _DatabaseOnly(BaseSettings):
    """Just the database URL, resolved exactly as Settings resolves it (environment, then
    .env, then the default), without requiring the other settings such as ADMIN_API_KEY."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str = Settings.model_fields["database_url"].default


def database_url_for_migrations() -> str:
    """The URL Alembic should migrate: always the same database the app connects to.

    Without this, `alembic upgrade head` on the host ignored .env and migrated the default
    SQLite file while the app connected to PostgreSQL (code review, 2026-12-16).
    """
    return _DatabaseOnly().database_url
