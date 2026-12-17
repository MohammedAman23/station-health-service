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

## 2026-12-16: Docker, Postgres and CI verification

Run on the second laptop (Windows 11, Docker Desktop 29.10, Python 3.12.10) by a Claude Code agent, following a setup checklist.

- **Environment problem (not the code):** Docker Desktop would not start because WSL was not installed. Fixed by running `wsl --install` in an admin PowerShell. No reboot was needed.
- **SQLite suite:** 81 passed, 1 skipped (the Postgres-only concurrency test). `ruff check` and `ruff format --check` are clean (CI runs both).
- **`docker compose up --build`:** the image builds, `migrate` runs `alembic upgrade head` and exits 0, and `api` reports healthy. `/healthz` returns `{"status":"ok"}` and `/docs` returns 200.
- **`scripts/seed.py` against the stack:** provisions 12 Stations and accepts 30 reports each. The retried report comes back `accepted` then `duplicate`, and the future timestamp gets 422 `future_timestamp`. Afterwards `/stations/poor-hygiene` lists the two degraded Stations and the flapping one (`low_score`, scores 55.7 to 58.3), `/metrics` gives per-region averages, the silent Station has `hygiene: null`, and an unknown Station returns 404.
- **Postgres suite** (throwaway `postgres:16-alpine` on port 5433): 82 passed, 0 skipped, including `test_concurrency.py`; coverage 97.4%, above the 90% floor.
- **Code fixes needed:** none.
- **Noted, not changed:** a `StarletteDeprecationWarning` about `httpx` in the test client. It is harmless and was left alone (no churn the day before submission).

## 2026-12-16: Docs drafted, graphify run

- **Docs:** on the second laptop, Claude Code drafted `docs/DESIGN.md`, `README.md` and `docs/WALKTHROUGH.md` from the brief, the ADRs, the glossary and this log. Every code-level claim was checked against the code (endpoints, status codes, indexes, test counts), and the README's curl examples were run against the live stack. Phrases that claimed more than this log shows were corrected (for example, who caught the Dockerfile bug, and who wrote the ADRs). DESIGN.md is about 3,300 words, over the 4-page budget; cuts happen in the final review.
- **graphify:** it had been installed on 15 Dec but never run. I ran it on the finished repository in code-only mode (`graphify update .`, a syntax-tree graph with no model calls) to plan the walkthrough. The graph has 547 nodes and 31 communities, and no import cycles. `ingest()` is the most connected node, which confirmed the walkthrough should be built around it. It also clustered `services/queries.py` with the database models, which shows that only ingest sits behind the repository interface. I kept that as designed: the interface exists where unit tests need a fake, and the read side is tested on a real database. It is answered in the walkthrough as an expected question. No code changed. The output (`graphify-out/`) is git-ignored.
- **Decided:** the AI-share estimate stands (about 90% or more of the code typed by the agent, design decisions mine). The override list lives in DESIGN.md section 9 only, and the README links to it.

## 2026-12-16: Independent review, bug fixes, doc corrections

**Review run** (three fresh agents, in parallel; none changed files): Claude Code's `/code-review` at `high` effort over `app/`, `tests/`, `migrations/` and `scripts/`; a cold "reader test" of DESIGN.md (the doc-coauthoring method: a fresh agent sees only the doc, answers ten likely reviewer questions, and flags contradictions, gaps and cuts); and a fact-check of README, DESIGN and WALKTHROUGH against the code and this log.

**Code bugs found, reproduced, then fixed test-first (I approved all six):**
- C1: the session dependency used FastAPI's default "request" scope, so the commit ran after the response was sent. A failed commit could follow a 201 (a lost report the Station never retries), and provisioning could return a key whose row was never saved. Reproduced with a probe on FastAPI 0.168.1. Fix: `Depends(get_session, scope="function")` everywhere, `fastapi>=0.168`. Test: a forced commit failure must return 500, not 201. It was checked to fail without the fix.
- C2: a timestamp such as `9999-12-31T23:59:59-05:00` raised OverflowError on conversion to UTC, which Pydantic does not catch: a 500 that lost the whole batch. Fix: re-raise as ValueError, so the item is quarantined as invalid.
- C3: `latency_ms`/`error_count` above 32-bit passed validation and failed the PostgreSQL INSERT (500). SQLite accepts them, so the SQLite tests never showed it. Fix: `le=2_147_483_647`.
- C4: NaN/Infinity and NUL characters crashed PostgreSQL writes (JSONB and text reject them). Fix: NUL is rejected in `firmware_version`, and quarantined payloads are made JSONB-safe (non-finite numbers stored as strings, NUL as U+FFFD).
- C5: two simultaneous provisioning requests for the same ID: the loser got a 500. Fix: an IntegrityError on flush becomes 409.
- C6: `alembic upgrade head` on the host ignored `.env` and migrated SQLite while the app used PostgreSQL. Fix: migrations resolve the URL exactly as the app does (`database_url_for_migrations()`).
- C2 to C4 all returned 500 on the live Docker stack before the fix and 422 (quarantined as invalid) after. Suite: 102 passed on PostgreSQL, 97% coverage; SQLite 101 passed, 1 skipped; ruff clean.

**Doc corrections from the fact-check:**
- The formula quirk is not limited to "few reports": it can occur with a full window when the flipped report's latency is about 1.5 s or more, but the drop is then tiny (97.50 to 97.37). My 16 Dec decision to leave it stands; its wording is corrected.
- Ingest does one primary-key lookup for duplicates, so it is not "no history read".
- The seed uses a fixed RNG, so its scores repeat on every run.
- `/healthz` is at the root, and the spec is at `/openapi.json`.
- The poor list cannot use the partial index for its Stale branch.
- Smaller wording fixes: what the concurrency test proves, the 3 metrics queries, the body cap needing a declared size, and Stale meaning "no authenticated request".

**From the reader test:** I added the leaked-key threat (forged healthy reports), the "422 is also quarantined" rule, 401/413 in the API table, and the Stale-vs-`is_poor` limit.

**Decisions:**
- I confirmed that I reviewed the tests as the specification and reviewed the ADRs.
- The scoring weights stay listed as my call: the agent proposed them, and I settled them after challenging its defence (round 1 to round 2 above).
- "Every architectural choice has an ADR" is softened to "the main ones" (keyset paging and display precision have none).
- DESIGN.md was cut from about 3,300 to about 2,100 words: 4 pages on A4 at 10.5pt.
- The graphify details now quoted in the README (`HealthReport` and `score_window()` next most connected; `app/domain` imports nothing outside itself) come from `graphify-out/GRAPH_REPORT.md` and a grep of the imports.

## 2026-12-16: Second review pass, before the push

Two more fresh reviews: `/code-review` at `high` on the uncommitted fixes, and an agent auditing the whole submission against the brief (requirements coverage, overstated claims, reviewer pitfalls). The audit found every brief requirement met.

**Two gaps in my own C4 fix (code review), fixed test-first:**
- C7: a lone UTF-16 surrogate (`"\ud800"`, valid JSON) was quarantined with the character intact, and PostgreSQL JSONB refused the INSERT: a 500. Lone surrogates now become U+FFFD like NUL. The integration test passes on SQLite either way, so it was checked on PostgreSQL to fail without the fix.
- C8: the payload clean-up was recursive, so a roughly 2 KB item nested 1,200 levels deep raised RecursionError and lost the batch. It is now iterative, and anything deeper than 64 levels is stored as a placeholder string.
- Result: 107 passed on PostgreSQL (97.6%), and SQLite 106 passed, 1 skipped.

**Claims corrected (audit):**
- Keyset paging does not keep a Station on its page if its score moves between requests (DESIGN, WALKTHROUGH and the `poor_stations` docstring now say so).
- "Re-run the seed before a demo" does not work, because a rerun skips existing Stations. The docs now say to reset with `down -v`.
- "Each was reproduced on the live stack" was true only for the PostgreSQL crashes. C1 was shown with a probe, and every fix has a test that fails without it.
- GLOSSARY "Stale" now matches the code (no authenticated request), and the quarantine reasons in GLOSSARY and ADR 0004 now include the implausible-timestamp reason.
- `.env.example` no longer says docker compose reads all of it.
- The README notes bash syntax (Git Bash on Windows) and the host ports used.
- A new limitation in DESIGN.md: a Station sending only rejected reports never goes Stale.

**Correction to my 16 Dec decision entry:** it names "score latency only over online reports" as a possible fix for the formula quirk. The code already does that. The real options are to weight latency by availability, or to let availability dominate, as DESIGN.md says.

## 2026-12-17: Final review before submission

Three checks before the push: a fresh clone built with `docker compose up --build`, seeded, with all 25 smoke checks passing; the full suite on PostgreSQL and SQLite; and two fresh review agents (code, and docs against the code and brief). No blockers.

**Fixed test-first (code review):**
- C9: a non-ASCII `X-Admin-Key` header returned 500, because `hmac.compare_digest` refuses non-ASCII strings. It now compares bytes and returns 401. The new test fails without the fix.
- Result: 108 passed on PostgreSQL (97.6%), and SQLite 107 passed, 1 skipped; ruff clean.

**Claims corrected (docs review):**
- `rebuild_state()` is a function, not a fleet-wide command. DESIGN.md and ADR 0005 now say a formula change applies to each Station at its next accepted report.
- ADR 0004 no longer says unauthenticated requests are logged and counted (they get 401 and nothing is stored). ADR 0006 now says only ingest sits behind the repository interface. ADR 0001 and 0005 wording now matches the code, and the open item in ADR 0005 is closed.
- README: wait for PostgreSQL before the test run, a second terminal for the seed, and the Git Bash venv path. The WALKTHROUGH no longer cites a stale line number.
- The compose file publishes PostgreSQL on localhost only.

**Found while I tried the Swagger UI myself (same day):**
- C10: Swagger's Authorize dialog offered only the admin key. Both key headers used FastAPI's default security scheme name, so the second overwrote the first in the OpenAPI spec, and Swagger had no way to send `X-Station-Key` (ingest always got 401 there; curl was unaffected). Each header now has its own scheme name (`AdminKey`, `StationKey`). A new test checks the spec and fails without the fix. Walked the whole flow on the live stack afterwards.
- The README now has a step-by-step Swagger flow (admin key to provision, station key to report, replace Swagger's placeholder values) and a table of what a report can get back.
- Result: 109 passed on PostgreSQL (97.6%), and SQLite 108 passed, 1 skipped; ruff clean.
