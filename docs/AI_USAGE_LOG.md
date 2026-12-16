# AI usage log

A running log kept during the build. The final AI usage notes are written from this log, not from memory.

Tools: Claude Code (Claude Opus) in the terminal, with these skills: `grill-with-docs` (design interview that writes the glossary and ADRs), `tdd`, `codebase-design`, `doc-coauthoring`, `graphify`, plus Claude Code's own review commands.

## 2026-12-15: Design interview (grill-with-docs), round 1

**Asked:** the agent turned the brief into 11 design questions, each with a recommended answer. I accepted, changed or rejected each one.

**Accepted as proposed:** vocabulary (Health Report / Hygiene Score / Poor Hygiene / Stale), Stale detection for silent stations, synchronous ingest shaped for a later queue (ADR 0001), sync SQLAlchemy over async (ADR 0002), batch endpoint.

**Changed by me:**
- **Duplicates:** the agent proposed dropping duplicates silently (idempotent 200). I asked to keep them as records excluded from scoring, because repeated duplicates are themselves an anomaly signal worth reporting on. I also asked what should happen when a duplicate's payload differs.
- **Future timestamps:** the agent proposed a 5-minute clock-skew tolerance. I asked for no future timestamps at all.
- **Batch semantics:** the agent proposed all-or-nothing validation. I asked for partial acceptance with a per-category rejected summary, because a station flushing a backlog after a network outage should not lose every report because one is bad.
- **Station identity:** the agent proposed one shared API key. I asked for a per-station identification key so spoofed reports are rejected, and to tie it to the region registry.
- **Score formula:** I accepted the config-driven weights but asked how the formula itself is defended. That is still open.
- **Score on write vs on read:** I did not accept the recommendation without more discussion. Still open.

## 2026-12-15: Design interview, round 2

**Accepted:** stations provisioned with per-station keys and region from the registry only (ADR 0003, after I asked for per-station identity). Single-station batches. The agent's written defense of the score formula, plus a per-factor breakdown in the API. First write wins for conflicting duplicates (409), exact duplicates return 200. Only authenticated rejects are quarantined. Batch response with per-reason counts. Anomaly counts in station status and metrics.

**Changed by me:**
- **Quarantine:** the agent pushed back on my flag-column idea and proposed a separate quarantine table. I agreed (ADR 0004). That table now holds every kind of reject, not only duplicates.
- **Clock skew:** the agent showed a scenario where strict rejection makes a healthy station with a fast clock look Stale, and offered a tolerance. I kept it strict: rejects are quarantined as `future_timestamp`, and NTP is listed as an operational dependency.
- **Backlog age:** the agent proposed a 7-day maximum age. I chose to accept any age for now, and raised the need for a cap on the number of entries instead. Still open.
- **Score cadence:** I proposed scoring as a periodic job (every 30 to 60 minutes) and questioned why the agent's per-write approach would scale with SQS. Still open.

## 2026-12-15: Design interview, rounds 3 and 4

- **Score cadence, settled:** the agent laid out the costs of my periodic-job idea (detection lag, a fleet-wide rescore spike every run, overlapping runs). It also corrected its own earlier framing: Stale detection already catches silent Stations whatever the scoring cadence. I chose score on write, but required it to be efficient at future scale, not just at the brief's size. That requirement produced the stored-window design (no history read on the write path), skipping old backlog reports, and scoring once per batch (ADR 0005). The periodic job is kept for fleet analytics.
- **Backlog age:** the agent raised a clock-reset-to-1970 scenario. I accepted a sanity floor (`implausible_timestamp` before 2020) with no upper age limit. Per-station rate limits and retention live in the design doc, not the code.
- **Accepted:** metrics computed from `station_state` (average of per-Station averages, documented), the seven-endpoint API, Stale based on server receive time rather than report time, and the four-table schema with a natural `(station_id, ts)` key so the table can be partitioned later.
- **Changed by me:** score display precision is 2 decimals, not 1 (a client can always drop a digit, never recover one).
- **Flagged for re-evaluation during testing:** the stored window and the schema.

## 2026-12-15: Design interview, round 5, and test plan

- **I challenged:** whether the layout still counts as a microservice at Staff level. The agent's answer is recorded as ADR 0006: one bounded context with its own data is one service, splitting it over a shared DB would be a distributed monolith, and the first real split at scale is an ingest worker.
- **I asked:** to test with mock data instead of spinning up a database. The agent warned that mocking the SQLAlchemy session couples tests to query details, and proposed an in-memory fake repository with the same interface instead. I chose: fake repository for unit tests, real DB for integration tests (the brief requires those).
- **Test seams I agreed:** domain scoring and window (pure), the ingest service (on the fake repository), the HTTP API (integration, real DB), and a parity test that the incremental `station_state` equals one rebuilt from `health_reports` (the risk in ADR 0005).
- **Accepted:** keyset (cursor) paging for the poor list, Stale stations listed first, the code layout, and config checked at startup.
- **Added by me:** database settings (pool size and so on) in the config, not just scoring knobs. Code must be commented throughout so I can explain every file in the next round.

## 2026-12-15: Build, test-first (tdd skill)

**How the code was written:** Claude Code wrote the code in vertical slices: one failing test, then the code to pass it. The order was scoring (pure) -> window (pure) -> ingest service on the fake repository -> integration tests -> SQL adapter, HTTP layer and migrations. I set the design and the test seams beforehand. The agent proposed each test before writing the implementation.

**Where AI helped:** boilerplate (SQLAlchemy models, the Alembic migration, the FastAPI routers, the Dockerfile, compose, the CI workflow), and test cases derived from the design decisions. Each agreed rule from the interview became a named test.

**Problems caught by checks rather than by eye:**
- The migration-parity test (models vs Alembic) failed on its first run: the model had `payload` NOT NULL and the migration allowed NULL. That kind of drift would only have shown up at deploy time.
- Dockerfile: the first draft ran `pip install .` with a stub package, which could shadow the real code in `/srv/app`. Fixed during review, before Docker was ever run.
- The smoke test showed about 2 s per request from the seed script. The cause was Windows/Python resolving `localhost` to IPv6 first, a client-side issue, not the service. Measured server-side: a 500-report batch takes 40 ms and a single report about 25 ms (SQLite, laptop).
- Design detail found while coding: `window` is a reserved word in SQL, so the column is `score_window`.

**Still unverified (no Docker on this laptop):** the Postgres-only concurrency test, the Docker image build, `docker compose up`, and the CI workflow. These run tomorrow on the second laptop and in GitHub Actions.

**Open for my review:** the formula quirk below (do I accept it or change it), and re-checking the stored window and the schema, which I flagged in round 4.
- Formula quirk the agent raised: a report flipping from offline to online can LOWER the score if that report's latency is very bad. For example, with 2 reports, one online at 200 ms and one offline, flipping the offline one to online at 5000 ms adds +0.25 availability but drops the latency factor from 1 to 0 (-0.3). Monotonicity is only property-tested for latency and errors, not availability.

## 2026-12-16: Formula quirk, decided

- **I decided:** keep the formula as is. The brief says not to over-engineer, and the quirk (an offline->online flip with very bad latency can lower the score) only shows up with few reports in the window and extreme latency. It goes in DESIGN.md under known limitations / future scope, with the possible fix (score latency only over online reports, or make availability dominate) left for product to decide.
