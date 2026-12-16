"""Unit tests for the Hygiene Score formula (app/domain/scoring.py).

Expected values are worked out by hand from the formula in ADR 0005 / the design doc,
never recomputed the way the code computes them, so a formula bug cannot hide here.

Formula under test (defaults):
    score = 100 * (0.5 * availability + 0.3 * latency_factor + 0.2 * error_factor)
    availability   = online reports / all reports in the window
    latency_factor = 1 at <= 200 ms, linear down to 0 at >= 1000 ms (online reports only)
    error_factor   = 1 - avg_errors / 10, clamped to [0, 1]
    poor           = score < 60 (compared unrounded)
"""

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.domain.scoring import Observation, ScoringConfig, score_window

T0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
DEFAULT = ScoringConfig()


def obs(i: int, online: bool = True, latency: int = 100, errors: int = 0) -> Observation:
    """Build the i-th observation one minute apart, so timestamps never collide."""
    return Observation(
        ts=T0 + timedelta(minutes=i), online=online, latency_ms=latency, error_count=errors
    )


def test_a_perfect_window_scores_100_and_is_not_poor():
    result = score_window([obs(i) for i in range(20)], DEFAULT)
    assert result.score == pytest.approx(100.0)
    assert result.is_poor is False


def test_worked_example_mixed_window():
    # 12 online reports at 600 ms with 2 errors each, 8 offline reports with 0 errors.
    # availability = 12/20 = 0.6
    # latency      = 1 - (600 - 200) / 800 = 0.5
    # errors       = 1 - ((12*2 + 8*0) / 20) / 10 = 1 - 0.12 = 0.88
    # score        = 100 * (0.5*0.6 + 0.3*0.5 + 0.2*0.88) = 62.6  -> not poor
    window = [obs(i, latency=600, errors=2) for i in range(12)]
    window += [obs(12 + i, online=False, latency=0) for i in range(8)]

    result = score_window(window, DEFAULT)

    assert result.availability == pytest.approx(0.6)
    assert result.latency_factor == pytest.approx(0.5)
    assert result.error_factor == pytest.approx(0.88)
    assert result.score == pytest.approx(62.6)
    assert result.avg_latency_ms == pytest.approx(600.0)
    assert result.is_poor is False


def test_an_all_offline_window_scores_at_most_20_and_is_poor():
    # No online report: availability 0, latency factor 0 (no evidence), errors 1.0 -> 20.
    result = score_window([obs(i, online=False, latency=0) for i in range(5)], DEFAULT)
    assert result.score == pytest.approx(20.0)
    assert result.avg_latency_ms is None
    assert result.is_poor is True


def test_offline_reports_do_not_count_toward_latency():
    # The offline report claims 9999 ms, which must be ignored: only the 100 ms online one counts.
    result = score_window([obs(0, latency=100), obs(1, online=False, latency=9999)], DEFAULT)
    assert result.latency_factor == pytest.approx(1.0)
    assert result.avg_latency_ms == pytest.approx(100.0)


@pytest.mark.parametrize(
    ("latency", "expected_factor"),
    [(0, 1.0), (200, 1.0), (600, 0.5), (1000, 0.0), (5000, 0.0)],
)
def test_latency_factor_is_flat_then_linear_then_clamped(latency, expected_factor):
    result = score_window([obs(0, latency=latency)], DEFAULT)
    assert result.latency_factor == pytest.approx(expected_factor)


@pytest.mark.parametrize(("errors", "expected_factor"), [(0, 1.0), (5, 0.5), (10, 0.0), (50, 0.0)])
def test_error_factor_falls_linearly_and_clamps_at_zero(errors, expected_factor):
    result = score_window([obs(0, errors=errors)], DEFAULT)
    assert result.error_factor == pytest.approx(expected_factor)


def test_poor_is_decided_on_the_unrounded_score():
    # Only latency counts here, tuned so the factor is 1 - 40004/100000 = 0.59996.
    # The score 59.996 would display as 60.00, but it is below 60 and must be poor.
    cfg = ScoringConfig(
        weight_availability=0.0,
        weight_latency=1.0,
        weight_errors=0.0,
        latency_good_ms=0,
        latency_bad_ms=100_000,
    )
    result = score_window([obs(0, latency=40_004)], cfg)
    assert round(result.score, 2) == 60.00
    assert result.is_poor is True


def test_an_empty_window_cannot_be_scored():
    with pytest.raises(ValueError):
        score_window([], DEFAULT)


# Property tests: the defense of the formula says "worse inputs can never raise the score".
# Hypothesis generates hundreds of windows to try to break that claim.

observations = st.builds(
    Observation,
    ts=st.just(T0),
    online=st.booleans(),
    latency_ms=st.integers(min_value=0, max_value=5000),
    error_count=st.integers(min_value=0, max_value=50),
)


@given(window=st.lists(observations, min_size=1, max_size=20), extra=st.integers(1, 5000))
def test_more_latency_never_raises_the_score(window, extra):
    worse = [Observation(o.ts, o.online, o.latency_ms + extra, o.error_count) for o in window]
    assert score_window(worse, DEFAULT).score <= score_window(window, DEFAULT).score + 1e-9


@given(window=st.lists(observations, min_size=1, max_size=20), extra=st.integers(1, 50))
def test_more_errors_never_raise_the_score(window, extra):
    worse = [Observation(o.ts, o.online, o.latency_ms, o.error_count + extra) for o in window]
    assert score_window(worse, DEFAULT).score <= score_window(window, DEFAULT).score + 1e-9


@given(window=st.lists(observations, min_size=1, max_size=20))
def test_the_score_always_stays_between_0_and_100(window):
    assert 0.0 <= score_window(window, DEFAULT).score <= 100.0
