"""The safety net for ADR 0005: the incrementally maintained state must equal a state rebuilt
from scratch out of health_reports, whatever order and grouping reports arrived in."""

import random
from datetime import timedelta

from sqlalchemy.orm import Session

from app.db.rebuild import rebuild_state
from app.db.sql_repository import SqlIngestRepository
from app.domain.scoring import ScoringConfig
from app.services.ingest import ingest
from app.services.stations import provision_station
from tests.integration.conftest import START

CFG = ScoringConfig(window_size=5)  # small window so eviction and skip-old both happen


def raw(minute: int, rng: random.Random) -> dict:
    return {
        "station_id": "ST-1",
        "timestamp": (START - timedelta(minutes=minute)).isoformat(),
        "connectivity_status": rng.choice(["online", "online", "offline"]),
        "latency_ms": rng.randint(0, 2000),
        "error_count": rng.randint(0, 15),
        "firmware_version": "1.0.0",
    }


def test_incremental_state_matches_a_rebuild_from_history(engine):
    rng = random.Random(42)  # fixed seed: the same "random" scenario on every run
    minutes = list(range(1, 41))
    rng.shuffle(minutes)  # 40 reports arriving completely out of order
    batches = [minutes[i : i + rng.randint(1, 6)] for i in range(0, 40, 6)]

    with Session(engine) as s, s.begin():
        provision_station(s, "ST-1", "south", START)

    for batch in batches:
        with Session(engine) as s, s.begin():
            ingest(
                SqlIngestRepository(s, START),
                station_id="ST-1",
                items=[raw(m, rng) for m in batch],
                now=START,
                scoring=CFG,
                timestamp_floor=START - timedelta(days=365),
            )

    with Session(engine) as s, s.begin():
        incremental = SqlIngestRepository(s, START).lock_state("ST-1")
    with Session(engine) as s, s.begin():
        rebuilt = rebuild_state(s, "ST-1", CFG, START)

    assert incremental.window == rebuilt.window
    assert incremental.latest == rebuilt.latest
    assert incremental.breakdown == rebuilt.breakdown
