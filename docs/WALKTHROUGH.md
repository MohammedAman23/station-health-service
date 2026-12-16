# Walkthrough: the 5-minute tour

The order I would show the code to an interviewer. Follow one Health Report from the HTTP request to its score, then the read side, then why it is built this way and what I cut.

## 0. Run it (30 seconds)

```bash
docker compose up --build                          # db -> migrate -> api
docker compose run --rm api python scripts/seed.py # 12 Stations, 3 Regions
```

Open http://localhost:8000/docs. `GET /api/v1/stations/poor-hygiene` shows BLR-003 and JAI-001 (slow and error-prone) and DEL-002 (often offline). `GET /api/v1/stations/BLR-003/health` shows *why*: it is mostly online, but its average latency is around 900 ms or more, so its latency factor is close to 0. (The seed data is random, so exact numbers vary.)

## 1. One report, from POST to score (2 minutes)

The design was drawn so that **one function, `ingest()`, is the hub**. The code graph confirms it: `ingest()` is the most connected node in the codebase.

| Step | Where | What happens |
|---|---|---|
| 1 | `app/api/reports.py` `post_report()` | Thin HTTP layer: takes the raw body, calls the service, maps the outcome to a status code with the `SINGLE_STATUS` table (201, 200, 403, 409, 422). |
| 2 | `app/api/deps.py` `require_station()` | Hashes the `X-Station-Key` and looks the Station up by that hash. Unknown key: 401, and nothing is stored. |
| 3 | `app/services/ingest.py` `ingest()` | **Locks this Station's `station_state` row** (line 91), so a concurrent duplicate cannot slip past the check below. Locks only this Station, never the fleet. |
| 4 | same, then `app/domain/reports.py` | Classifies each item. Pydantic `HealthReport` (strict types, timezone required) -> station mismatch -> future timestamp -> before 2020 -> duplicate or conflicting duplicate. Every reject goes to `quarantined_reports` with its reason. |
| 5 | `app/domain/window.py` `merge_into_window()` | Merges accepted reports into the stored 20-report window, ordered by *report* time, so late reports land in the right place. If nothing changed (a very old backlog report), it skips rescoring. |
| 6 | `app/domain/scoring.py` `score_window()` | Pure function: availability, latency factor, error factor, weighted sum, `is_poor`. No database, no HTTP. |
| 7 | `app/db/sql_repository.py` | One insert into `health_reports`, one update of the `station_state` row. No read of history. |
| 8 | `app/api/deps.py` `get_session()` | One transaction per request: commit, or roll back on an exception. A rejected report is *returned* as a 422, not raised, so its quarantine row still commits. |

The point to make: **the write cost is constant.** One insert plus one single-row update, whether the Station has 20 reports or 20 million.

## 2. The read side (1 minute)

`app/services/queries.py`: every query reads `station_state`, one row per Station, and never the report history.

- `station_health()`: the latest report plus the score breakdown, so an operator sees why a Station is poor.
- `poor_stations()`: Stale first (they are the blind spots), then worst score. It uses the partial index on `is_poor` and keyset paging, so pages do not skip or repeat Stations while scores move.
- `fleet_metrics()`: one `GROUP BY` region over `station_state`.
- Stale is computed at read time from `last_seen_at`. A Station that never reported counts from its provisioning time, so a charger installed but never online also shows up.

## 3. Why it is built this way (1 minute)

One line each. The ADRs hold the full argument.

| Decision | Why | Rejected |
|---|---|---|
| Synchronous ingest, shaped for a queue (0001) | A reviewer runs one `docker compose up`. `ingest()` has no HTTP in it, so an SQS consumer calls it unchanged later. | A queue now: double the moving parts for load I cannot demo. |
| Sync SQLAlchemy (0002) | A few short DB calls per request, and no fan-out. Async buys little here. | asyncpg: harder tests for no gain. |
| Provisioned Stations, per-Station keys (0003) | One leaked key cannot write for other Stations. Region is master data. | One shared key: anyone holding it can invent Stations. |
| Quarantine table (0004) | Rejects are anomaly signals, and a separate table means no query can count them by accident. | A flag column: one forgotten `WHERE` skews every score. |
| Score on write, stored window (0005) | The poor list is an indexed read, and the write cost is constant at any fleet size. | Score on read (scans history); a periodic job (detection lag, rescore spikes). |
| One microservice (0006) | One bounded context with its own data. | Ingest and query over a shared DB: a distributed monolith. |

**A question to expect:** only ingest sits behind a repository interface. `services/queries.py` and `services/stations.py` use SQLAlchemy directly; the code graph clusters `queries.py` with the database models. That is where the interface pays off. The ingest rules have about 25 unit tests that need an in-memory fake. The read side *is* SQL (partial index, keyset paging, `GROUP BY`), so it is tested against a real database. An interface there would only wrap the SQL it exists to test.

## 4. How it is tested (30 seconds)

- `tests/unit/`: scoring and the window are pure. The ingest rules run on `tests/unit/fake_repository.py`. Hypothesis checks that worse latency or more errors can never raise the score.
- `tests/integration/`: the HTTP API against a real database, plus three safety nets:
  - `test_migrations.py`: the models and migrations match.
  - `test_rebuild_parity.py`: the incremental state equals one rebuilt from history.
  - `test_concurrency.py`: parallel ingests for one Station serialize and lose nothing (PostgreSQL only).
- CI runs all of it on PostgreSQL 16, with a 90% coverage floor. Coverage is 97%.

## 5. What I cut, and how I would do it

- **A queue:** API Gateway -> SQS -> ECS consumers calling the same `ingest()`.
- **Alerting:** an outbox row on each poor transition -> SNS -> PagerDuty, plus a scheduled sweep for Stale.
- **Partitioning and retention for `health_reports`:** by day on `ts`, which is already in the primary key.
- **A dashboard:** the read endpoints already carry the data.
- **The formula quirk:** an offline report turning online with very bad latency can lower the score. It only shows with few reports and extreme latency. I documented it rather than add complexity; the fix is a product call.

DESIGN.md sections 4, 5 and 11 have the details.
