"""HTTP + real database: provisioning, authentication and both ingest endpoints."""

from tests.integration.conftest import ADMIN_KEY, make_report

REPORTS = "/api/v1/health-reports"
BATCH = "/api/v1/health-reports/batch"


def station_key(key: str) -> dict:
    return {"X-Station-Key": key}


# --- Provisioning (ADR 0003) -----------------------------------------------------------------


def test_provisioning_requires_the_admin_key(client):
    body = {"station_id": "ST-1", "region": "south"}
    assert client.post("/api/v1/stations", json=body).status_code == 401
    wrong = {"X-Admin-Key": "nope-nope-nope-nope"}
    assert client.post("/api/v1/stations", json=body, headers=wrong).status_code == 401


def test_provisioning_twice_is_a_conflict(client, provision):
    provision("ST-1")
    resp = client.post(
        "/api/v1/stations",
        json={"station_id": "ST-1", "region": "south"},
        headers={"X-Admin-Key": ADMIN_KEY},
    )
    assert resp.status_code == 409


def test_a_bad_station_id_is_rejected_at_provisioning(client):
    resp = client.post(
        "/api/v1/stations",
        json={"station_id": "bad id!", "region": "south"},
        headers={"X-Admin-Key": ADMIN_KEY},
    )
    assert resp.status_code == 422


# --- Authentication -------------------------------------------------------------------------


def test_ingest_without_a_valid_key_is_401_and_stores_nothing(client, clock, provision):
    provision("ST-1")
    assert client.post(REPORTS, json=make_report(clock)).status_code == 401
    assert (
        client.post(REPORTS, json=make_report(clock), headers=station_key("forged")).status_code
        == 401
    )

    health = client.get("/api/v1/stations/ST-1/health").json()
    assert health["latest_report"] is None
    assert health["quarantined_recent"] == {}  # unauthenticated junk is never stored (R2-Q7)


# --- Single report ---------------------------------------------------------------------------


def test_an_accepted_report_shows_up_in_the_station_health(client, clock, provision):
    key = provision("ST-1")
    resp = client.post(REPORTS, json=make_report(clock, latency_ms=150), headers=station_key(key))

    assert resp.status_code == 201
    assert resp.json()["status"] == "accepted"
    health = client.get("/api/v1/stations/ST-1/health").json()
    assert health["latest_report"]["latency_ms"] == 150
    assert health["hygiene"]["score"] == 100.0
    assert health["hygiene"]["reports_in_window"] == 1


def test_an_exact_retry_is_200_duplicate(client, clock, provision):
    key = provision("ST-1")
    report = make_report(clock)
    client.post(REPORTS, json=report, headers=station_key(key))

    resp = client.post(REPORTS, json=report, headers=station_key(key))
    assert resp.status_code == 200
    assert resp.json()["status"] == "duplicate"


def test_a_conflicting_duplicate_is_409_and_the_first_write_wins(client, clock, provision):
    key = provision("ST-1")
    client.post(REPORTS, json=make_report(clock, latency_ms=100), headers=station_key(key))

    resp = client.post(REPORTS, json=make_report(clock, latency_ms=900), headers=station_key(key))
    assert resp.status_code == 409
    health = client.get("/api/v1/stations/ST-1/health").json()
    assert health["latest_report"]["latency_ms"] == 100
    assert health["quarantined_recent"] == {"conflicting_duplicate": 1}


def test_an_invalid_report_is_422_and_still_quarantined(client, clock, provision):
    # The quarantine row must survive the non-2xx response (same transaction, committed).
    key = provision("ST-1")
    resp = client.post(REPORTS, json=make_report(clock, latency_ms=-1), headers=station_key(key))

    assert resp.status_code == 422
    assert "latency_ms" in resp.json()["detail"]
    health = client.get("/api/v1/stations/ST-1/health").json()
    assert health["quarantined_recent"] == {"invalid": 1}


def test_a_future_timestamp_is_422(client, clock, provision):
    key = provision("ST-1")
    resp = client.post(REPORTS, json=make_report(clock, minutes_ago=-1), headers=station_key(key))
    assert resp.status_code == 422
    assert resp.json()["status"] == "future_timestamp"


def test_a_report_for_another_station_is_403(client, clock, provision):
    key = provision("ST-1")
    provision("ST-2")
    resp = client.post(
        REPORTS, json=make_report(clock, station_id="ST-2"), headers=station_key(key)
    )
    assert resp.status_code == 403


def test_a_non_json_body_is_422(client, provision):
    key = provision("ST-1")
    resp = client.post(
        REPORTS,
        content=b"not json",
        headers={**station_key(key), "Content-Type": "application/json"},
    )
    assert resp.status_code == 422


def test_an_oversized_body_is_413(client, provision):
    key = provision("ST-1")
    resp = client.post(
        BATCH, content=b"x" * 5000, headers={**station_key(key), "Content-Type": "application/json"}
    )
    assert resp.status_code == 413


# --- Batch (R2-Q10) --------------------------------------------------------------------------


def test_a_batch_accepts_partially_and_reports_every_reason(client, clock, provision):
    key = provision("ST-1")
    existing = make_report(clock, minutes_ago=10)
    client.post(REPORTS, json=existing, headers=station_key(key))

    batch = [
        make_report(clock, minutes_ago=3),
        make_report(clock, minutes_ago=2, latency_ms=-5),  # invalid
        existing,  # exact duplicate of a stored report
        make_report(clock, minutes_ago=1),
    ]
    resp = client.post(BATCH, json={"reports": batch}, headers=station_key(key))

    assert resp.status_code == 200
    body = resp.json()
    assert body["accepted"] == 2
    assert body["rejected"]["invalid"] == 1
    assert body["rejected"]["duplicate"] == 1
    assert [e["index"] for e in body["errors"]] == [1]  # duplicates are not errors


def test_a_batch_over_the_limit_is_422_and_nothing_is_stored(client, clock, provision):
    key = provision("ST-1")  # the test settings allow at most 5 per batch
    batch = [make_report(clock, minutes_ago=m) for m in range(1, 7)]
    resp = client.post(BATCH, json={"reports": batch}, headers=station_key(key))

    assert resp.status_code == 422
    assert client.get("/api/v1/stations/ST-1/health").json()["latest_report"] is None


def test_an_empty_batch_is_422(client, provision):
    key = provision("ST-1")
    assert client.post(BATCH, json={"reports": []}, headers=station_key(key)).status_code == 422


def test_a_backlog_batch_sets_the_latest_report_by_timestamp(client, clock, provision):
    key = provision("ST-1")
    # A Station flushing buffered reports newest-first after an outage.
    batch = [make_report(clock, minutes_ago=m, latency_ms=m) for m in (1, 5, 3, 4, 2)]
    client.post(BATCH, json={"reports": batch}, headers=station_key(key))

    health = client.get("/api/v1/stations/ST-1/health").json()
    assert health["latest_report"]["latency_ms"] == 1  # the minute-1 report is the newest
    assert health["hygiene"]["reports_in_window"] == 5
