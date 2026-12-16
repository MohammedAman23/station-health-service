"""Unit tests for the ingest seam (app/services/ingest.py), run on the in-memory fake repository.

Each test is one rule agreed in the design interview (GLOSSARY.md, ADRs 0003-0005):
first write wins, duplicates and conflicts are quarantined, batches accept partially,
no future timestamps, a plausibility floor, Station mismatch, late reports, last-seen.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.domain.scoring import ScoringConfig
from app.services.ingest import ingest
from tests.unit.fake_repository import FakeRepository

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
FLOOR = datetime(2020, 1, 1, tzinfo=UTC)


def report(minute_offset: int = -1, **overrides) -> dict:
    """A valid raw report (as parsed from JSON), `minute_offset` minutes from NOW."""
    raw = {
        "station_id": "ST-1",
        "timestamp": (NOW + timedelta(minutes=minute_offset)).isoformat(),
        "connectivity_status": "online",
        "latency_ms": 100,
        "error_count": 0,
        "firmware_version": "1.4.2",
    }
    raw.update(overrides)
    return raw


def run(repo: FakeRepository, items: list, *, now=NOW, window_size: int = 20):
    return ingest(
        repo,
        station_id="ST-1",
        items=items,
        now=now,
        scoring=ScoringConfig(window_size=window_size),
        timestamp_floor=FLOOR,
    )


@pytest.fixture
def repo() -> FakeRepository:
    return FakeRepository()


# --- Acceptance and scoring -----------------------------------------------------------------


def test_an_accepted_report_is_stored_and_scores_the_station(repo):
    result = run(repo, [report()])

    assert result.accepted == 1
    assert len(repo.reports) == 1
    state = repo.states["ST-1"]
    assert state.breakdown is not None
    assert state.breakdown.score == pytest.approx(100.0)
    assert state.latest is not None and state.latest.latency_ms == 100


def test_received_time_is_recorded_on_every_stored_report(repo):
    run(repo, [report()])
    assert list(repo.received_at.values()) == [NOW]


def test_last_seen_is_server_time_not_report_time(repo):
    run(repo, [report(minute_offset=-30)])
    assert repo.states["ST-1"].last_seen_at == NOW


def test_a_late_report_does_not_replace_the_latest_one(repo):
    run(repo, [report(minute_offset=-1, latency_ms=111)])
    run(repo, [report(minute_offset=-5, latency_ms=555)])  # older report arrives later

    assert repo.states["ST-1"].latest.latency_ms == 111  # latest = highest timestamp
    assert len(repo.reports) == 2  # but the late one is still stored


def test_a_report_older_than_a_full_window_is_stored_without_changing_the_score(repo):
    run(repo, [report(minute_offset=-1), report(minute_offset=-2)], window_size=2)
    score_before = repo.states["ST-1"].breakdown.score

    run(repo, [report(minute_offset=-60, connectivity_status="offline")], window_size=2)

    assert len(repo.reports) == 3
    assert repo.states["ST-1"].breakdown.score == score_before


# --- Duplicates (ADR 0004: first write wins) ------------------------------------------------


def test_an_exact_duplicate_is_quarantined_and_not_stored_twice(repo):
    run(repo, [report()])
    result = run(repo, [report()])

    assert result.accepted == 0
    assert result.rejected["duplicate"] == 1
    assert len(repo.reports) == 1
    assert repo.reasons() == ["duplicate"]


def test_an_exact_duplicate_is_not_listed_as_an_error(repo):
    # A retry is a success from the client's point of view: nothing to fix.
    run(repo, [report()])
    assert run(repo, [report()]).errors == []


def test_a_conflicting_duplicate_is_quarantined_and_the_first_write_wins(repo):
    run(repo, [report(latency_ms=100)])
    result = run(repo, [report(latency_ms=999)])

    assert result.rejected["conflicting_duplicate"] == 1
    assert repo.states["ST-1"].latest.latency_ms == 100
    assert repo.quarantined[0].payload["latency_ms"] == 999  # raw payload kept for forensics


def test_the_same_instant_in_another_timezone_is_a_duplicate(repo):
    run(repo, [report(timestamp="2026-12-15T11:00:00+00:00")])
    result = run(repo, [report(timestamp="2026-12-15T16:30:00+05:30")])
    assert result.rejected["duplicate"] == 1


def test_duplicates_inside_one_batch_are_caught(repo):
    result = run(repo, [report(), report(), report(latency_ms=7)])

    assert result.accepted == 1
    assert result.rejected["duplicate"] == 1
    assert result.rejected["conflicting_duplicate"] == 1


# --- Validation and time rules ---------------------------------------------------------------


def test_a_batch_accepts_the_valid_reports_and_quarantines_the_invalid_one(repo):
    items = [report(minute_offset=-3), report(minute_offset=-2, latency_ms=-5), report(-1)]
    result = run(repo, items)

    assert result.accepted == 2
    assert result.rejected["invalid"] == 1
    assert [e.index for e in result.errors] == [1]
    assert "latency_ms" in result.errors[0].detail


@pytest.mark.parametrize(
    "bad",
    [
        {"connectivity_status": "maybe"},
        {"timestamp": "2026-12-15T11:00:00"},  # no timezone
        {"error_count": "3"},  # strings are not coerced into numbers
        {"latency_ms": 12.5},
        {"firmware_version": ""},
        {"station_id": "has spaces"},
    ],
)
def test_invalid_fields_are_quarantined(repo, bad):
    assert run(repo, [report(**bad)]).rejected["invalid"] == 1


def test_a_non_object_item_is_quarantined_as_invalid(repo):
    result = run(repo, ["not a report"])
    assert result.rejected["invalid"] == 1
    assert repo.quarantined[0].payload == "not a report"


def test_a_report_one_second_in_the_future_is_quarantined(repo):
    result = run(repo, [report(timestamp=(NOW + timedelta(seconds=1)).isoformat())])
    assert result.rejected["future_timestamp"] == 1
    assert repo.reports == {}


def test_a_report_stamped_exactly_now_is_accepted(repo):
    assert run(repo, [report(timestamp=NOW.isoformat())]).accepted == 1


def test_a_report_before_the_floor_is_quarantined_as_implausible(repo):
    result = run(repo, [report(timestamp="1970-01-01T00:05:00Z")])
    assert result.rejected["implausible_timestamp"] == 1


def test_a_very_old_report_after_the_floor_is_accepted(repo):
    # No upper age limit (design decision R3-Q2): any plausible backlog is welcome.
    assert run(repo, [report(timestamp="2021-06-01T00:00:00Z")]).accepted == 1


def test_a_report_for_another_station_is_quarantined_under_the_sender(repo):
    result = run(repo, [report(station_id="ST-OTHER")])

    assert result.rejected["station_mismatch"] == 1
    assert repo.quarantined[0].station_id == "ST-1"  # the authenticated sender


# --- Liveness -----------------------------------------------------------------------------


def test_a_station_whose_reports_are_all_rejected_is_still_seen(repo):
    # Clock-drift case: the Station is talking to us, so it must not look Stale.
    run(repo, [report(timestamp=(NOW + timedelta(minutes=5)).isoformat())])

    state = repo.states["ST-1"]
    assert state.last_seen_at == NOW
    assert state.breakdown is None  # but there is still nothing to score


def test_the_result_counts_every_reason_even_when_zero(repo):
    result = run(repo, [report()])
    assert result.rejected == {
        "duplicate": 0,
        "conflicting_duplicate": 0,
        "invalid": 0,
        "future_timestamp": 0,
        "implausible_timestamp": 0,
        "station_mismatch": 0,
    }


# --- Hostile but well-formed input (code review, 2026-12-16) ---------------------------------
# Each of these used to crash the request with a 500 and lose the whole batch. A bad item
# must be quarantined as invalid while the rest of the batch is still accepted.


@pytest.mark.parametrize("timestamp", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"])
def test_a_timestamp_that_overflows_utc_is_invalid_not_a_crash(repo, timestamp):
    result = run(repo, [report(timestamp=timestamp), report()])
    assert [o.reason and o.reason.value for o in result.outcomes] == ["invalid", None]


@pytest.mark.parametrize("field", ["latency_ms", "error_count"])
def test_a_count_too_large_for_the_database_column_is_invalid(repo, field):
    # The columns are 32-bit integers; a larger value would fail the INSERT on PostgreSQL.
    result = run(repo, [report(**{field: 2_147_483_648}), report(minute_offset=-2)])
    assert [o.reason and o.reason.value for o in result.outcomes] == ["invalid", None]


def test_the_largest_32_bit_count_is_still_accepted(repo):
    result = run(repo, [report(latency_ms=2_147_483_647, error_count=2_147_483_647)])
    assert result.accepted == 1


def test_a_nul_character_in_firmware_version_is_invalid(repo):
    # PostgreSQL text and JSONB cannot hold NUL, so it must never reach an INSERT.
    result = run(repo, [report(firmware_version="1.0\x00")])
    assert repo.reasons() == ["invalid"]
    assert result.accepted == 0


@pytest.mark.parametrize(
    "bad",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        "a\x00b",
        {"k\x00": [float("nan")]},
        "\ud800",  # a lone UTF-16 surrogate: valid JSON, rejected by JSONB
        {"\udfff": "x"},
    ],
)
def test_a_quarantined_payload_is_always_storable_as_jsonb(repo, bad):
    import json

    run(repo, [report(latency_ms=bad)])
    payload = repo.quarantined[0].payload
    # allow_nan=False raises on NaN/Infinity, exactly like PostgreSQL's JSONB parser.
    text = json.dumps(payload, allow_nan=False)
    assert "\\u0000" not in text and "\x00" not in text
    assert not any(0xD800 <= ord(c) <= 0xDFFF for c in json.dumps(payload, ensure_ascii=False))


def test_a_very_deeply_nested_item_is_stored_without_crashing(repo):
    deep: list = []
    for _ in range(1200):
        deep = [deep]
    result = run(repo, [deep, report()])
    assert [o.reason and o.reason.value for o in result.outcomes] == ["invalid", None]
