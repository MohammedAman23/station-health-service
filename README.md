# Station Health Service

A small FastAPI microservice that ingests health reports from EV charging stations, keeps a **network hygiene score** (0 to 100) for each station, flags stations with poor hygiene, and exposes REST APIs for a NOC to query station health and fleet metrics.

- **Design document:** [`docs/DESIGN.md`](docs/DESIGN.md): architecture, schema, API, scaling to 100K+ stations, extensions, security, testing, CI/CD, AWS mapping, AI.
- **Decisions:** [`docs/adr/`](docs/adr) holds six short architecture decision records. [`GLOSSARY.md`](GLOSSARY.md) defines the domain terms (Station, Health Report, Hygiene Score, Poor Hygiene, Stale, Quarantined Report).
- **AI usage:** the [summary](#ai-usage-notes) is below, and the full running log is [`docs/AI_USAGE_LOG.md`](docs/AI_USAGE_LOG.md).
- **Walkthrough:** [`docs/WALKTHROUGH.md`](docs/WALKTHROUGH.md), a 5-minute tour of the code.

Stack: Python 3.12, FastAPI, SQLAlchemy 2, PostgreSQL 16, Alembic, pytest, Docker, GitHub Actions.

## Run it locally (Docker)

Needs Docker with Compose. Commands below are bash: on Windows use Git Bash (in PowerShell, `curl` is a different command and `&&` and `\` line breaks do not work), or use the Swagger UI. The stack publishes ports 8000 (API) and 5432 (PostgreSQL); stop a local PostgreSQL first, or change the `5432:5432` mapping in `docker-compose.yml`.

```bash
cp .env.example .env              # Windows: copy .env.example .env
docker compose up --build         # PostgreSQL, then migrations, then the API
```

- Swagger UI: http://localhost:8000/docs (the OpenAPI spec is at `/openapi.json`)
- Health probe: http://localhost:8000/healthz

In a second terminal, load demo data: 12 stations in 3 regions, including degraded, flapping and silent ones.

```bash
docker compose run --rm api python scripts/seed.py
```

Then try `GET /api/v1/stations/poor-hygiene`, `GET /api/v1/metrics` and `GET /api/v1/stations/BLR-003/health` in Swagger. Read endpoints need no key. The seeded stations stop reporting once the seed finishes, so after 15 minutes they show as Stale and join the poor-hygiene list: that is the Stale rule working.

### Sending reports from Swagger

Write endpoints use two different keys, and Swagger only sends a key after you enter it under **Authorize** (the padlock, top right). A missing or wrong key gives 401.

1. **Provision a station with the admin key.** Click **Authorize**, enter `local-dev-admin-key-change-me` (the `ADMIN_API_KEY` in `.env`) under **AdminKey**, then call `POST /api/v1/stations` with `{"station_id": "DEMO-001", "region": "south"}`. Copy the `station_key` from the response: it is shown only once.
2. **Report as that station with its own key.** Click **Authorize** again and paste the `station_key` under **StationKey**. The admin key is not accepted on ingest (401 `missing or invalid X-Station-Key`).
3. **Send a report** with `POST /api/v1/health-reports`. Swagger pre-fills placeholder values (a random `station_id`, `2147483647` for the numbers): replace them. The `station_id` must be the station the key belongs to, and the timestamp must not be in the future, for example `{"station_id": "DEMO-001", "timestamp": "2026-12-17T09:30:00Z", "connectivity_status": "online", "latency_ms": 120, "error_count": 0, "firmware_version": "2.4.0"}`.
4. **Read it back** with `GET /api/v1/stations/DEMO-001/health`.

The seeded stations' keys are not printed, so provision your own station to send reports.

Stop and delete the data with `docker compose down -v`.

## Try the API by hand

A station must be provisioned before it can report. Provisioning returns its key exactly once.

```bash
# 1. Provision a station (admin key from .env)
curl -X POST http://localhost:8000/api/v1/stations \
  -H "X-Admin-Key: local-dev-admin-key-change-me" -H "Content-Type: application/json" \
  -d '{"station_id": "DEMO-001", "region": "south"}'
# -> {"station_id": "DEMO-001", "region": "south", "station_key": "<key>"}

# 2. Send a health report with that station's key (the timestamp must not be in the future)
curl -X POST http://localhost:8000/api/v1/health-reports \
  -H "X-Station-Key: <key>" -H "Content-Type: application/json" \
  -d '{"station_id": "DEMO-001", "timestamp": "2026-12-16T10:00:00Z", "connectivity_status": "online",
       "latency_ms": 120, "error_count": 0, "firmware_version": "2.4.0"}'
# -> 201 {"status": "accepted", "detail": null}

# 3. Read it back
curl http://localhost:8000/api/v1/stations/DEMO-001/health
```

What a single report can get back (rejected reports are kept in a quarantine table with their reason, never scored):

| Response | When |
|---|---|
| `201 accepted` | A new report |
| `200 duplicate` | The exact same report again (a safe retry) |
| `401` | No key, an unknown key, or the admin key used on ingest |
| `403 station_mismatch` | The key belongs to a different `station_id` |
| `409 conflicting_duplicate` | Same station and timestamp, different content |
| `409` on `POST /stations` | That `station_id` is already provisioned |
| `422 invalid` | Bad shape or types, no timezone on the timestamp, or a number above 2147483647 (the PostgreSQL integer limit; exactly 2147483647 is accepted) |
| `422 future_timestamp` / `implausible_timestamp` | A timestamp after server time (no tolerance), or before 2020 |

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/stations` | Provision a station and get its key (admin) |
| `POST /api/v1/health-reports` | Ingest one report (station key) |
| `POST /api/v1/health-reports/batch` | Ingest up to 500 reports from one station (station key) |
| `GET /api/v1/stations/{station_id}/health` | Latest report, score with its breakdown, Stale flag, recent rejects |
| `GET /api/v1/stations/poor-hygiene` | Poor Hygiene stations, Stale first, cursor-paged |
| `GET /api/v1/metrics` | Fleet and per-region counts, average score and latency, top rejects |

## Run the tests

```bash
python -m venv .venv
source .venv/bin/activate         # Windows: source .venv/Scripts/activate (Git Bash) or .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest                            # SQLite: 108 passed, 1 skipped (a PostgreSQL-only test)
ruff check . && ruff format --check .
```

Against PostgreSQL, as CI does (a throwaway database on port 5433):

```bash
docker run -d --name pg-test -e POSTGRES_USER=station -e POSTGRES_PASSWORD=station \
  -e POSTGRES_DB=station_health_test -p 5433:5432 postgres:16-alpine
until docker exec pg-test pg_isready -U station -d station_health_test >/dev/null 2>&1; do sleep 1; done
export TEST_DATABASE_URL=postgresql+psycopg://station:station@localhost:5433/station_health_test
pytest --cov --cov-fail-under=90  # 109 passed, about 97% coverage
docker rm -f pg-test
```

On PowerShell, set the variable with `$env:TEST_DATABASE_URL = "..."` instead of `export`.

CI (`.github/workflows/ci.yml`) runs lint and the PostgreSQL test suite in parallel on every push, then builds the Docker image.

## Configuration

Every setting is an environment variable. [`.env.example`](.env.example) lists them with their defaults. The main ones:

| Variable | Default | Meaning |
|---|---|---|
| `ADMIN_API_KEY` | (required, 16+ chars) | Protects station provisioning |
| `WEIGHT_AVAILABILITY` / `WEIGHT_LATENCY` / `WEIGHT_ERRORS` | 0.5 / 0.3 / 0.2 | Score weights; must sum to 1.0, checked at startup |
| `SCORE_WINDOW_SIZE` | 20 | Number of recent reports the score uses |
| `LATENCY_GOOD_MS` / `LATENCY_BAD_MS` | 200 / 1000 | Latency counts fully at or below 200 ms, not at all at 1000 ms |
| `ERRORS_BAD` | 10 | Average errors per report that scores zero on errors |
| `POOR_THRESHOLD` | 60 | Below this score a station has Poor Hygiene |
| `STALE_AFTER_SECONDS` | 900 | Silence after which a station is Stale (also Poor Hygiene) |

## Project layout

```
app/
  domain/     pure logic: report contract, scoring formula, scoring window (no DB, no HTTP)
  services/   ingest (the single write path), queries (the read side), repository interface
  db/         SQLAlchemy models, the SQL repository, session setup, state rebuild
  api/        FastAPI routers, auth dependencies, request limits
  main.py     app factory: config, routers, middleware
migrations/   Alembic schema migrations
scripts/      seed.py: demo fleet loaded through the public API
tests/
  unit/        scoring, window and ingest rules, on an in-memory fake repository
  integration/ the HTTP API against a real database (SQLite locally, PostgreSQL in CI)
docs/         DESIGN.md, ADRs, AI usage log, walkthrough
```

## Assumptions

- **Stations are provisioned before they report.** The report payload has no region, so region is master data recorded when a station is provisioned (in production it would come from the asset inventory). Reports from unknown stations or with wrong keys get 401 and are not stored.
- **A report is identified by `(station_id, timestamp)`.** An exact repeat is a harmless retry (200). The same key with different content is a conflict (409). Both are kept in a quarantine table as anomaly signals, never scored.
- **Station clocks are accurate (NTP).** Future timestamps are rejected with no tolerance, and timestamps before 2020 are treated as a reset clock. Both are quarantined, not lost.
- **The score covers the last 20 reports**, whatever their age. A station that goes silent is caught by the Stale rule instead.
- **Read endpoints are open** for this exercise. Production would put them behind SSO (see DESIGN.md, section 6).
- **No reporting rate is given.** For the scaling section I assumed one report per station per minute.
- **The optional dashboard is not built.** The poor-hygiene and metrics endpoints carry the data it would show.

Known limitations, and how I would handle them, are in DESIGN.md section 10.

## AI usage notes

**Tools.** Claude Code (Claude Opus) in the terminal, across the whole project: design, code, tests, Docker and CI, verification, and drafting these docs. It ran with installed skills that structure the work: `grill-with-docs` (a design interview), `tdd` (test-first build), `graphify` (a knowledge graph of the code), and for the final review Claude Code's `/code-review` plus the reader-testing step of `doc-coauthoring` (a fresh agent reads DESIGN.md cold and answers a reviewer's questions).

**Ideating before implementation.** No code was written until the design was settled.
- **`grill-with-docs`:** the agent turned the brief into design questions, each with a recommended answer, and interviewed me over five rounds. I accepted, changed or rejected each answer. The output was `GLOSSARY.md` and the six ADRs, written before the first line of code, and every agreed rule later became a named test.

**Reviewing the finished code: `graphify`.** It was installed on 15 Dec but not used during design. On 16 Dec I ran it on the finished repository in code-only mode (`graphify update .`: a syntax-tree graph, no model calls), to plan [`docs/WALKTHROUGH.md`](docs/WALKTHROUGH.md). What it showed:
- `ingest()` is the most connected node, followed by `HealthReport` and `score_window()`. The single write seam in the design is the real hub, so the walkthrough is built around it.
- There are no import cycles, and `app/domain` imports nothing outside itself.
- It clustered `services/queries.py` with the database models: only ingest sits behind the repository interface. That changed nothing in the code, but it is now an expected question, answered in the walkthrough.

**Where I overrode the AI.** The agent's first proposals were often the simple, permissive option: drop duplicates silently, one shared key, a clock-skew tolerance. I changed several of them. The list, and how each change shaped the design, is in [DESIGN.md section 9](docs/DESIGN.md#9-ai-in-this-project).

**Where AI was most helpful.** Boilerplate: models, migration, routers, Dockerfile, compose, CI. Turning each design decision into test cases. Laying out options with their costs during the design interview. It also raised one problem against its own work: the formula quirk in DESIGN.md section 10.

**Where it struggled or needed refinement.**
- Drift between the model and the migration (`payload` NOT NULL in one, nullable in the other). A parity test caught it, not a reader.
- The first Dockerfile could let a stub package shadow the real code. It was caught in review, before Docker was ever run.
- It framed the score-cadence trade-off wrongly at first, then corrected itself: Stale detection catches silent stations whatever the scoring cadence.
- The code it wrote passed every test on SQLite and PostgreSQL, yet an independent AI code review found six real bugs, and a second pass on the fixes found two more: the commit ran after the response was sent (a client could get 201 for a lost report), values PostgreSQL cannot store (above 32-bit, NaN, NUL, lone UTF-16 surrogates, deeply nested items, overflowing timestamps) crashed requests, a provisioning race returned 500, and migrations ignored `.env` on the host. With my approval each was fixed test-first, with a test that fails without the fix; the commit-timing bug was reproduced with a probe on FastAPI, and the PostgreSQL crashes on the running stack. A separate fact-check of these docs against the code found claims that were stronger than the code, which were corrected.

**My workflow for AI suggestions.**
1. Decide first: every architectural choice went through the interview, and the main ones are recorded as ADRs (written by the agent from my answers, and reviewed by me).
2. Tests before code: the agent proposed each test before writing the implementation, and I reviewed the tests as the specification.
3. Verify on real infrastructure: the integration suite runs on PostgreSQL in CI. The Docker stack was built, migrated and seeded on a second machine before submission.
4. Review independently: a separate code-review pass and a cold read of the design doc, then fixes test-first.
5. Own it: every file is commented so I can explain any line, and nothing was committed without my review.

**AI-generated vs human-written (rough estimate).**
- Code, tests, Docker and CI: about 90% or more typed by the agent, to decisions and tests I reviewed.
- Design decisions: mine. The agent proposed, and I accepted, changed or rejected each one (see DESIGN.md section 9).
- Documentation: drafted by the agent from the ADRs and the log, then reviewed and cut by me.
