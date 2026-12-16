"""Integration test fixtures: the real app, a real database, a controllable clock.

Which database:
  * default: a throwaway SQLite file (fast, no setup, runs on any laptop)
  * TEST_DATABASE_URL=postgresql+psycopg://...: real PostgreSQL. CI does this, and that run is
    the one that counts, because row locks, JSONB and timestamptz only behave for real there.

The schema is created by running the Alembic migrations, not create_all(), so every test
run also proves the migrations work.
"""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text

from app.config import Settings
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
ADMIN_KEY = "test-admin-key-0123456789"
START = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)

# Children before parents, so deleting rows never violates a foreign key.
TABLES = ["quarantined_reports", "health_reports", "station_state", "stations"]


class Clock:
    """A clock the tests move by hand, injected into the app instead of the real time."""

    def __init__(self, now: datetime = START):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now += timedelta(**kwargs)


@pytest.fixture(scope="session")
def database_url(tmp_path_factory) -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    return f"sqlite:///{tmp_path_factory.mktemp('db') / 'test.db'}"


@pytest.fixture(scope="session")
def migrated(database_url) -> str:
    """Run every migration once per test session."""
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    command.downgrade(cfg, "base")  # start clean even if a previous run crashed
    command.upgrade(cfg, "head")
    return database_url


@pytest.fixture
def engine(migrated) -> Engine:
    eng = create_engine(migrated)
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def _clean_tables(request):
    """Empty every table before each integration test (cheaper than re-migrating)."""
    if "migrated" not in request.fixturenames and "client" not in request.fixturenames:
        yield
        return
    url = request.getfixturevalue("migrated")
    eng = create_engine(url)
    with eng.begin() as conn:
        for table in TABLES:
            conn.execute(text(f"DELETE FROM {table}"))  # noqa: S608  (fixed table names)
    eng.dispose()
    yield


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def settings(migrated) -> Settings:
    return Settings(
        database_url=migrated, admin_api_key=ADMIN_KEY, batch_max=5, max_body_bytes=4096
    )


@pytest.fixture
def client(settings, clock) -> TestClient:
    with TestClient(create_app(settings, clock=clock)) as c:
        yield c


@pytest.fixture
def provision(client):
    """Provision a Station through the API and return its Station Key."""

    def _provision(station_id: str = "ST-1", region: str = "south") -> str:
        resp = client.post(
            "/api/v1/stations",
            json={"station_id": station_id, "region": region},
            headers={"X-Admin-Key": ADMIN_KEY},
        )
        assert resp.status_code == 201, resp.text
        return resp.json()["station_key"]

    return _provision


def make_report(clock: Clock, station_id: str = "ST-1", minutes_ago: float = 1, **overrides):
    raw = {
        "station_id": station_id,
        "timestamp": (clock.now - timedelta(minutes=minutes_ago)).isoformat(),
        "connectivity_status": "online",
        "latency_ms": 100,
        "error_count": 0,
        "firmware_version": "1.4.2",
    }
    raw.update(overrides)
    return raw
