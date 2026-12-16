"""The Hygiene Score: a 0-100 judgement of a Station's network health.

This module is pure: it takes the Station's recent observations and the formula settings,
and returns a score with its breakdown. It knows nothing about databases or HTTP, so the
same function serves the HTTP ingest path today and a queue consumer at scale (ADR 0001).

Formula (all weights and limits come from ScoringConfig / environment variables):

    score = 100 * (w_avail * availability + w_lat * latency_factor + w_err * error_factor)

    availability   share of reports in the window that say "online"
    latency_factor 1.0 at or below latency_good_ms, falling linearly to 0.0 at latency_bad_ms.
                   Averaged over ONLINE reports only: an offline report's latency is meaningless.
                   With no online report at all there is no evidence of good latency, so 0.0.
    error_factor   1 - (average error_count / errors_bad), clamped to [0, 1]

Why these weights (the short defense; the design doc has the long one):
  * availability (50%): an offline charger strands a driver and loses revenue.
  * latency (30%): slow links degrade session start and remote commands, but the station works.
  * errors (20%): the noisiest signal, often transient, so it counts least.
Each factor is 0..1 and the score is their weighted sum, so the API can show WHY a station
is poor. Worse latency or more errors can never raise the score (property-tested).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Observation:
    """The part of a Health Report that scoring needs. Kept small because a Station's last
    N observations are stored on its state row (ADR 0005)."""

    ts: datetime
    online: bool
    latency_ms: int
    error_count: int


@dataclass(frozen=True, slots=True)
class ScoringConfig:
    """Formula settings. Defaults match the documented formula; Settings overrides them."""

    window_size: int = 20
    weight_availability: float = 0.5
    weight_latency: float = 0.3
    weight_errors: float = 0.2
    latency_good_ms: int = 200
    latency_bad_ms: int = 1000
    errors_bad: int = 10
    poor_threshold: float = 60.0


@dataclass(frozen=True, slots=True)
class ScoreBreakdown:
    """The score plus every input to it, so operators (and tests) can see why."""

    score: float  # unrounded; the API rounds to 2 decimals for display only
    availability: float
    latency_factor: float
    error_factor: float
    avg_latency_ms: float | None  # None when no report in the window was online
    is_poor: bool


def _clamp01(value: float) -> float:
    """Keep a factor inside [0, 1] so no single input can push the score out of range."""
    return max(0.0, min(1.0, value))


def score_window(window: Sequence[Observation], cfg: ScoringConfig) -> ScoreBreakdown:
    """Score a Station from its observation window (normally its last cfg.window_size reports).

    Raises ValueError on an empty window: a Station with no accepted reports has no score,
    and callers must represent that as "no score yet", not as 0.
    """
    if not window:
        raise ValueError("cannot score an empty window")

    total = len(window)
    online = [o for o in window if o.online]

    availability = len(online) / total

    if online:
        avg_latency: float | None = sum(o.latency_ms for o in online) / len(online)
        # Linear ramp: 1.0 at the "good" latency, 0.0 at the "bad" one, clamped outside.
        span = cfg.latency_bad_ms - cfg.latency_good_ms
        latency_factor = _clamp01(1.0 - (avg_latency - cfg.latency_good_ms) / span)
    else:
        # All offline: no evidence the link is fast, so give no latency credit.
        avg_latency = None
        latency_factor = 0.0

    # Errors count across ALL reports: an offline report can still carry an error count.
    avg_errors = sum(o.error_count for o in window) / total
    error_factor = _clamp01(1.0 - avg_errors / cfg.errors_bad)

    score = 100.0 * (
        cfg.weight_availability * availability
        + cfg.weight_latency * latency_factor
        + cfg.weight_errors * error_factor
    )

    return ScoreBreakdown(
        score=score,
        availability=availability,
        latency_factor=latency_factor,
        error_factor=error_factor,
        avg_latency_ms=avg_latency,
        # Compared on the UNROUNDED score: 59.996 displays as 60.00 but is still poor.
        is_poor=score < cfg.poor_threshold,
    )
