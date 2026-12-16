"""Concurrent ingest of the SAME report must accept it exactly once (PostgreSQL only).

This is what the per-Station row lock (SELECT ... FOR UPDATE on station_state) is for:
without it, two requests could both pass the duplicate check and the second insert would
fail on the primary key with a 500. SQLite allows only one writer at a time, so it cannot
show the race: this test runs only against real PostgreSQL (CI, docker compose).
"""

import threading
from datetime import timedelta

import pytest
from sqlalchemy.orm import Session

from app.db.sql_repository import SqlIngestRepository
from app.domain.scoring import ScoringConfig
from app.services.ingest import ingest
from app.services.stations import provision_station
from tests.integration.conftest import START

pytestmark = pytest.mark.postgres


def test_the_same_report_sent_twice_concurrently_is_accepted_once(engine):
    if engine.dialect.name != "postgresql":
        pytest.skip("needs PostgreSQL row locks")

    with Session(engine) as s, s.begin():
        provision_station(s, "ST-1", "south", START)

    report = {
        "station_id": "ST-1",
        "timestamp": (START - timedelta(minutes=1)).isoformat(),
        "connectivity_status": "online",
        "latency_ms": 100,
        "error_count": 0,
        "firmware_version": "1.0.0",
    }
    start_together = threading.Barrier(2)
    outcomes: list[str] = []
    errors: list[BaseException] = []

    def worker():
        try:
            with Session(engine) as s, s.begin():
                start_together.wait()  # release both threads at the same moment
                result = ingest(
                    SqlIngestRepository(s, START),
                    station_id="ST-1",
                    items=[report],
                    now=START,
                    scoring=ScoringConfig(),
                    timestamp_floor=START - timedelta(days=365),
                )
                outcomes.append(
                    result.outcomes[0].reason.value if result.outcomes[0].reason else "accepted"
                )
        except BaseException as exc:  # surface thread failures in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert sorted(outcomes) == ["accepted", "duplicate"]
