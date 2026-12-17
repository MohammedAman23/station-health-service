"""Fixes from the 2026-12-16 code review, tested against the real database.

On PostgreSQL (CI) these are the cases that used to fail: values SQLite accepts but
PostgreSQL rejects, and a commit that ran only after the response had been sent.
"""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import database_url_for_migrations
from app.services.stations import StationAlreadyExists, provision_station
from tests.integration.conftest import START, make_report

REPORTS = "/api/v1/health-reports"


def test_a_failed_commit_is_never_answered_with_201(client, clock, provision):
    """The commit must run BEFORE the response is sent. Otherwise a client can get 201
    for a report that was rolled back, and it will never retry (lost data)."""
    key = provision()
    real_factory = client.app.state.session_factory

    class FailingCommit(Session):
        def commit(self):
            raise RuntimeError("simulated commit failure (connection lost)")

    def failing_factory():
        session = real_factory()
        session.__class__ = FailingCommit
        return session

    # A client that returns 500s instead of re-raising, so we see what the Station sees.
    station = TestClient(client.app, raise_server_exceptions=False)
    client.app.state.session_factory = failing_factory
    try:
        resp = station.post(REPORTS, json=make_report(clock), headers={"X-Station-Key": key})
    finally:
        client.app.state.session_factory = real_factory
    assert resp.status_code == 500  # with the old behaviour this was 201
    # The report really was not saved, and nobody was told it was.
    health = client.get("/api/v1/stations/ST-1/health").json()
    assert health["latest_report"] is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"latency_ms": 3_000_000_000},
        {"error_count": 3_000_000_000},
        {"latency_ms": float("nan")},
        {"latency_ms": float("inf")},
        {"firmware_version": "1.0\x00"},
        {"timestamp": "9999-12-31T23:59:59-05:00"},
    ],
    ids=["latency-int32", "errors-int32", "nan", "infinity", "nul", "utc-overflow"],
)
def test_hostile_values_are_422_and_quarantined_not_500(client, clock, provision, overrides):
    key = provision()
    # Sent as raw text: httpx refuses to encode NaN/Infinity, but a Station's firmware might,
    # and Python's json parser (used by FastAPI) accepts them.
    body = json.dumps(make_report(clock, **overrides), allow_nan=True)
    resp = client.post(
        REPORTS,
        content=body,
        headers={"X-Station-Key": key, "Content-Type": "application/json"},
    )
    assert resp.status_code == 422, resp.text
    health = client.get("/api/v1/stations/ST-1/health").json()
    assert health["quarantined_recent"] == {"invalid": 1}


def test_a_provisioning_race_is_409_not_500(client, provision, engine):
    """Two requests for the same new station_id: both pass the existence check, and the
    second INSERT hits the primary key. That must surface as 'already exists' (409)."""
    provision("ST-RACE")
    with Session(engine) as session:
        # Simulate losing the race: the existence check saw no row.
        session.get = lambda *args, **kwargs: None
        with pytest.raises(StationAlreadyExists):
            provision_station(session, "ST-RACE", "south", START)


def test_migrations_read_the_same_env_file_as_the_app(tmp_path, monkeypatch):
    """Host runs: `alembic upgrade head` must migrate the database the app will use."""
    (tmp_path / ".env").write_text(
        "DATABASE_URL=postgresql+psycopg://u:p@localhost:5432/from_env_file\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert database_url_for_migrations().endswith("/from_env_file")

    monkeypatch.setenv("DATABASE_URL", "sqlite:///./from_environment.db")
    assert database_url_for_migrations() == "sqlite:///./from_environment.db"


def test_a_lone_surrogate_is_quarantined_not_500(client, clock, provision):
    """JSON allows "\\ud800" (half of a UTF-16 pair); PostgreSQL JSONB refuses to store it."""
    key = provision()
    body = json.dumps(make_report(clock, firmware_version="SURROGATE")).replace(
        "SURROGATE", "\\ud800"
    )
    resp = client.post(
        REPORTS, content=body, headers={"X-Station-Key": key, "Content-Type": "application/json"}
    )
    assert resp.status_code == 422, resp.text
    health = client.get("/api/v1/stations/ST-1/health").json()
    assert health["quarantined_recent"] == {"invalid": 1}


def test_a_deeply_nested_batch_item_is_quarantined_and_the_rest_accepted(client, clock, provision):
    """A 1,200-level nested item is tiny on the wire and parses fine, but must not crash the
    quarantine write (it used to raise RecursionError and lose the whole batch)."""
    key = provision()
    deep = "[" * 1200 + "]" * 1200
    good = json.dumps(make_report(clock))
    body = '{"reports": [' + deep + ", " + good + "]}"
    resp = client.post(
        REPORTS + "/batch",
        content=body,
        headers={"X-Station-Key": key, "Content-Type": "application/json"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["accepted"] == 1
    assert resp.json()["rejected"]["invalid"] == 1


def test_a_non_ascii_admin_key_is_401_not_500(client):
    # Starlette decodes header bytes as latin-1; hmac.compare_digest raises on non-ASCII str.
    response = client.post(
        "/api/v1/stations",
        json={"station_id": "ADM-001", "region": "south"},
        headers={"X-Admin-Key": "caf\xe9-not-the-key".encode("latin-1")},
    )
    assert response.status_code == 401
