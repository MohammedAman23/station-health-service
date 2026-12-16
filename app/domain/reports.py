"""The Health Report contract and the reasons a report can be quarantined.

Validation lives here, in one Pydantic model, so the single endpoint, the batch endpoint
and (at scale) the queue consumer all apply exactly the same rules.

Rules that need the current time (no future timestamps, the plausibility floor) are not
here: they belong to the ingest service, which is given a clock it can be tested with.
"""

from datetime import UTC
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from app.domain.scoring import Observation

# The latency_ms and error_count columns are 32-bit integers. Anything larger must be
# rejected here as invalid, or PostgreSQL fails the INSERT and the whole request with a 500.
INT32_MAX = 2_147_483_647

# Station IDs go into URLs, logs and SQL indexes: keep them short and boring.
StationId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")]


# A Literal rather than an Enum: it renders inline in the OpenAPI schema (no $defs), which
# matters because the ingest endpoints publish this model's schema by hand (see api/reports.py).
ConnectivityStatus = Literal["online", "offline"]


class QuarantineReason(StrEnum):
    """Why a report from an authenticated Station was not accepted (ADR 0004)."""

    DUPLICATE = "duplicate"  # exact repeat of a stored report: a harmless retry
    CONFLICTING_DUPLICATE = "conflicting_duplicate"  # same station+timestamp, different data
    INVALID = "invalid"  # failed the field rules below
    FUTURE_TIMESTAMP = "future_timestamp"  # timestamp after server time (strict, no tolerance)
    IMPLAUSIBLE_TIMESTAMP = "implausible_timestamp"  # before the floor, e.g. clock reset to 1970
    STATION_MISMATCH = "station_mismatch"  # a report for a Station other than the key's owner


class HealthReport(BaseModel):
    """One validated Health Report, exactly as the brief defines the payload."""

    # frozen: a report is a fact about the past and is never edited after validation.
    # extra="ignore": newer firmware may add fields; we ignore them rather than reject the
    # report, so a fleet-wide firmware rollout cannot take ingest down.
    model_config = ConfigDict(frozen=True, extra="ignore")

    station_id: StationId
    # AwareDatetime rejects timestamps without a timezone: "12:00" is ambiguous across regions.
    timestamp: AwareDatetime
    connectivity_status: ConnectivityStatus
    # strict=True rejects "120" (string), 120.5 (float) and true (bool) instead of coercing them.
    latency_ms: int = Field(ge=0, le=INT32_MAX, strict=True)
    error_count: int = Field(ge=0, le=INT32_MAX, strict=True)
    firmware_version: str = Field(min_length=1, max_length=64)

    @field_validator("firmware_version")
    @classmethod
    def _no_nul(cls, value: str) -> str:
        """PostgreSQL text cannot store a NUL character: reject it here, not at INSERT."""
        if "\x00" in value:
            raise ValueError("must not contain a NUL character")
        return value

    @field_validator("timestamp")
    @classmethod
    def _to_utc(cls, value):
        """Store everything in UTC so +05:30 and Z versions of the same instant are equal,
        which is what duplicate detection relies on."""
        try:
            return value.astimezone(UTC)
        except OverflowError:
            # e.g. 9999-12-31T23:59:59-05:00 is a valid ISO timestamp whose UTC instant is past
            # year 9999. OverflowError is not a ValueError, so Pydantic would let it escape as
            # a 500; re-raising as ValueError makes it an ordinary invalid report.
            raise ValueError("timestamp is out of range when converted to UTC") from None

    def observation(self) -> Observation:
        """The slice of this report that the Hygiene Score uses."""
        return Observation(
            ts=self.timestamp,
            online=self.connectivity_status == "online",
            latency_ms=self.latency_ms,
            error_count=self.error_count,
        )
