# Station Health Service: design

A small service that ingests Health Reports from EV charging Stations, keeps a Hygiene Score for each Station, and tells a NOC which Stations need attention. Terms in **bold capitals** (Station, Health Report, Hygiene Score, Poor Hygiene, Stale, Quarantined Report) are defined in [`GLOSSARY.md`](../GLOSSARY.md). The six key decisions each have an ADR in [`docs/adr`](adr). This document is the overview and the "how it grows" story.

## 1. High-level architecture

```
 Station ──X-Station-Key──▶ POST /api/v1/health-reports[/batch] ─┐
 Operator ─X-Admin-Key────▶ POST /api/v1/stations (provision)    │   FastAPI (one service)
 NOC / dashboard ─────────▶ GET  /stations/{id}/health,          │   api/      HTTP, auth, schemas
                                 /stations/poor-hygiene,         │   services/ ingest + queries
                                 /metrics                        │   domain/   scoring, window (pure)
                                                                 │   db/       SQLAlchemy, Alembic
                                                                 ▼
                                                   PostgreSQL 16 (4 tables)
```

One service owns the whole Station Health context and its database ([ADR 0006](adr/0006-one-microservice-for-the-station-health-context.md)). Inside it, the layers depend inwards only:

- `domain/` is pure Python: the report contract, the scoring formula and the scoring window. No database, no HTTP.
- `services/ingest.py` is the single write seam. It takes a Station ID, raw items, a clock and a repository interface, and knows nothing about HTTP. Today the HTTP endpoints call it. At scale an SQS consumer calls the same function ([ADR 0001](adr/0001-synchronous-ingest-shaped-for-a-queue.md)).
- `services/queries.py` is the read side. Every query reads `station_state` (one row per Station), never the report history.
- `api/` is thin: auth, request limits, and mapping results to status codes.

**Request flow for one report:** authenticate the Station Key -> lock that Station's `station_state` row -> validate and classify the item (accepted, or one of six quarantine reasons) -> insert into `health_reports` or `quarantined_reports` -> merge into the stored 20-report window and rescore -> update `last_seen_at` -> commit. One transaction, one Station locked, no history read.

**Why synchronous ingest:** the brief asks for a small service a reviewer can start with one `docker compose up`. A queue adds a broker, a worker and eventual consistency, and its value only shows under load I cannot demonstrate locally. The code is shaped so the queue slots in without touching ingest logic (section 4).

**The Hygiene Score** is 0 to 100, computed from the Station's last 20 reports:

```
score = 100 * (0.5 * availability + 0.3 * latency_factor + 0.2 * error_factor)
availability   = share of reports that say "online"
latency_factor = 1.0 at <= 200 ms, falling linearly to 0.0 at 1000 ms (online reports only)
error_factor   = 1 - avg(error_count) / 10, clamped to [0, 1]
Poor Hygiene   = score < 60, or Stale (no report for 15 minutes)
```

Availability weighs most because an offline charger strands a driver. Latency degrades session starts but the charger still works. Error counts are the noisiest signal, so they weigh least. Each factor is returned in the API, so an operator sees *why* a Station is poor, not just that it is. Every weight and limit is an environment variable, validated at startup (weights must sum to 1.0).

## 2. Data model and schema

| Table | Holds | Key and indexes |
|---|---|---|
| `stations` | The registry: who may report, and their Region. Region is master data and never comes from a report ([ADR 0003](adr/0003-provisioned-stations-with-per-station-keys.md)). | PK `station_id`; unique `key_hash` (SHA-256 of the Station Key; the key itself is never stored) |
| `health_reports` | Accepted reports only. The source of truth for history. | PK `(station_id, ts)`: it *is* the idempotency rule, and it lets the table be range-partitioned by `ts` later. CHECK constraints on status, latency and errors. `received_at` gives ingest lag. |
| `station_state` | One row per Station, maintained on write: latest report, `last_seen_at`, the 20-report `score_window` (JSONB), the score and its three factors, `is_poor`. | PK `station_id`; index on `last_seen_at` (Stale); **partial** index on `hygiene_score WHERE is_poor`, so the poor list stays small even when 99% of the fleet is healthy |
| `quarantined_reports` | Every rejected report from an authenticated Station, with its reason and raw payload ([ADR 0004](adr/0004-quarantine-table-instead-of-flag-column.md)). | Index `(station_id, received_at)` for "recent rejects" and top offenders |

Two choices are worth defending:

- **Rejects go to their own table, not a flag column.** A flag means every scoring and metrics query needs `WHERE NOT is_duplicate`, and forgetting it once silently skews scores. A separate table makes that mistake impossible. Rejects are still kept because repeated duplicates, conflicts and future timestamps are anomaly signals (firmware bugs, retry storms, spoofing, clock drift).
- **The scoring window is stored on the state row** ([ADR 0005](adr/0005-score-on-write-with-stored-window.md)). So each ingest is one insert plus one single-row update, however large the history grows. The window is stored twice, so `rebuild_state()` regenerates it from `health_reports`, and a test checks the incremental path against the rebuilt one.

Timestamps are `timestamptz`, normalized to UTC on the way in, so `+05:30` and `Z` forms of the same instant are recognised as duplicates. Schema changes go through Alembic, and a test fails if the models and migrations drift apart.

## 3. API design

All endpoints are under `/api/v1`. The OpenAPI spec is generated by FastAPI and served at `/docs`.

| Method and path | Auth | Purpose |
|---|---|---|
| `POST /stations` | `X-Admin-Key` | Provision a Station with its Region. Returns the Station Key once. |
| `POST /health-reports` | `X-Station-Key` | One report. `201` accepted, `200` exact duplicate (a retry is a success), `403` report for a different Station, `409` conflicting duplicate, `422` invalid, future or implausible timestamp. |
| `POST /health-reports/batch` | `X-Station-Key` | Up to 500 reports from one Station, for flushing a backlog after an outage. Partial acceptance: returns the accepted count, per-reason rejected counts and per-item errors. |
| `GET /stations/{id}/health` | none (see section 6) | Latest report, score with its breakdown, Stale flag, recent quarantine counts. |
| `GET /stations/poor-hygiene` | none | Poor Hygiene Stations: Stale first (they are the blind spots), then lowest score. Keyset (cursor) paging, so pages stay fast and never skip or repeat Stations while scores move. |
| `GET /metrics` | none | Fleet and per-Region: Station count, poor count, Stale count, average score, average latency; top quarantine offenders in the last 24 hours. |
| `GET /healthz` | none | Readiness probe: checks the database is reachable. |

Rules a client can rely on:

- **First write wins.** A report is identified by `(station_id, timestamp)`. This is also what makes at-least-once delivery from a queue safe later.
- **Strict validation.** `"120"`, `120.5` and `true` are rejected for integer fields rather than coerced. Timestamps must carry a timezone. Unknown fields are ignored, so a firmware rollout that adds a field cannot take ingest down.
- **No future timestamps, no tolerance.** A Station with a fast clock lands in quarantine as `future_timestamp` instead of vanishing. Accurate Station clocks (NTP) are an operational dependency. Timestamps before 2020 are quarantined as `implausible_timestamp` (a clock reset to 1970).
- **Average latency in `/metrics`** is the average of each Station's window average, so one chatty Station cannot dominate its Region.

## 4. Scaling to 100K+ Stations

The brief gives no reporting rate, so I assume **one report per Station per minute**: about 1,700 reports per second sustained, 144M rows a day.

**What already scales:**
- Ingest cost is constant per report: one insert, one single-row update, no history read. The batch endpoint scores once per batch, not once per report, and a backlog report older than a full window is stored without rescoring.
- Locks are per Station, so concurrent ingests for different Stations never wait on each other.
- Every read hits `station_state` (100K rows), never the history. The poor list is a small partial-index scan. `/metrics` is one `GROUP BY` over 100K rows and can be cached for 30 seconds.
- The API processes are stateless and scale horizontally behind a load balancer.

**What changes at scale, in order:**
1. **Put a queue in front of the database.** API Gateway -> SQS -> ECS consumers calling the same `ingest()` function. The edge answers `202 received`, so duplicate and validation outcomes move to the quarantine table and metrics instead of the response. That is an API contract change I would version. A standard (not FIFO) queue is enough: ingest is idempotent, and the window merge sorts by report timestamp, so out-of-order delivery gives the same result. The HTTP tier becomes read-mostly and can point at read replicas.
2. **Partition `health_reports` by day** on `ts`. The primary key already includes `ts`, which PostgreSQL requires for this. At roughly 20 to 25 GB a day, keep 30 to 90 days hot, drop old partitions in one cheap operation, and archive to S3 (Parquet) for analytics. Scoring never reads this table, so its size does not slow ingest.
3. **Roll up history** into hourly per-Station aggregates for trends and dashboards, instead of querying raw rows.
4. **Pool connections** (RDS Proxy or PgBouncer) once there are many consumer tasks.

**Known limits I have not solved:** a site gateway reporting for many Stations would need a second kind of identity, because a batch carries one Station's reports. Stale is evaluated at read time, so nothing *happens* when a Station goes silent until someone asks (fixed by the alerting sweeper below).

## 5. Extensions

**Proactive alerting.** Today a Station becoming poor is a value someone has to query. To make it an event:
- Detect *transitions* on write (`is_poor` false -> true) and write them to an outbox table in the same transaction. A relay publishes them to SNS, which fans out to PagerDuty, Slack or a ticketing system. The outbox means an alert is never lost or sent for a rolled-back write.
- Add hysteresis (go poor below 60, clear above 65) so a Station hovering at 60 does not page every few minutes.
- Stale needs a clock, not a write. A scheduled job (EventBridge + Lambda, every minute) uses the existing `last_seen_at` index to find Stations that just went silent.
- Group alerts: 500 Stations in one Region going Stale together is one regional incident (probably a carrier or cloud outage), not 500 pages.

**Anomaly detection.** The service already collects the raw signals: quarantine counts per reason, the per-factor score breakdown and the latest firmware version per Station. Next steps, cheapest first:
- **Firmware correlation:** `GROUP BY latest_firmware` over poor Stations. One firmware version over-represented among poor Stations is the classic bad-rollout signal, and it is one query today.
- **Per-Station baselines:** a periodic job over the hourly roll-ups computes each Station's normal latency and error range, and flags deviations (for example, more than 3 standard deviations), so a Station that is "fine" by the fleet threshold but much worse than its own normal is caught early.
- **Quarantine spikes:** a jump in `conflicting_duplicate` or `future_timestamp` for one Station suggests a firmware bug, clock drift or a cloned key.

Fleet-wide analysis like this belongs in periodic jobs over history, not on the write path. That is the job scheduler's real home ([ADR 0005](adr/0005-score-on-write-with-stored-window.md) explains why scoring itself is not one).

**Multi-region redundancy.** Region is already master data on each Station, which makes **cells** the natural shape: each geography gets its own full stack (API, queue, consumers, Aurora), and a Station is routed to its home cell (DNS or a thin routing layer keyed on Station ID). A cell failure then affects one geography, not the fleet. For disaster recovery within a cell, Aurora Global Database keeps a replica in a second AWS region that can be promoted (RPO of seconds, RTO of minutes). Stations buffer reports during failover, and the idempotent `(station_id, timestamp)` key makes their retries safe. The global view (fleet metrics across cells) is a read-only aggregation, not a shared database.

## 6. Security

What the code does today:
- **Per-Station keys** ([ADR 0003](adr/0003-provisioned-stations-with-per-station-keys.md)): one leaked key can only write reports for its own Station, and a report naming another Station is quarantined as `station_mismatch`. Keys are 32 random bytes, stored only as a SHA-256 hash. A slow password hash is not needed for random keys.
- **Unknown Stations and wrong keys get 401 and nothing is stored**, so quarantine cannot be used to fill the disk.
- **Admin key** compared in constant time, required at startup (16+ characters), and never committed (`.env` is git-ignored).
- **Request limits:** a 1 MB body cap (413) and 500 items per batch. Strict typing on every field. All SQL goes through SQLAlchemy with bound parameters.
- **Container:** non-root user, no compilers in the runtime image. CI runs with read-only repository permissions.

Gaps, and what production would add:
- **The read endpoints are open.** Fine for a local demo, not for production: put them behind SSO (OIDC via Cognito or the company IdP) at API Gateway or the ALB, with read-only and admin roles.
- **Device identity:** replace static keys with mTLS device certificates (for example AWS IoT Core) or keys rotated by the asset platform. The auth check is one FastAPI dependency, so swapping it does not touch ingest logic.
- **Rate limiting** per Station and per IP at API Gateway or WAF, so one misbehaving Station cannot starve the rest.
- TLS terminated at the load balancer, secrets in AWS Secrets Manager, the database in private subnets, and an audit log of provisioning.

## 7. Testing strategy

82 tests in two layers, at 97% coverage on PostgreSQL. CI fails below 90%.

| Layer | What | How |
|---|---|---|
| Unit (51 tests) | Scoring, the window merge, the ingest rules | Pure functions, plus the ingest service on an **in-memory fake repository** with the same interface as the SQL one. No database, so they run in about a second. Property-based tests (Hypothesis) check that worse latency or more errors can never raise the score. |
| Integration (31 tests) | The HTTP API end to end, against a real database | SQLite locally for speed, PostgreSQL 16 in CI. They test the SQL, constraints and transactions for real. |
| Safety nets | The places a bug would be silent | *Migration parity*: models and Alembic migrations must match. *Rebuild parity*: the incrementally maintained `station_state` must equal one rebuilt from `health_reports`. *Concurrency* (PostgreSQL only): parallel ingests for one Station serialize on its row lock and lose nothing. |

I chose a fake repository over mocking the SQLAlchemy session because mocks couple tests to query details, so every refactor breaks them without finding bugs. Every rule settled in the design interview became a named test before its code was written.

Not covered, and next: a load test (Locust or k6) to confirm the per-report cost holds, and contract tests if other teams consume the API.

## 8. CI/CD

**Built** (`.github/workflows/ci.yml`, green on GitHub Actions): on every push and pull request, `lint` (ruff check and format) and `test` (full suite against a PostgreSQL 16 service container, with the 90% coverage floor) run in parallel. `docker` builds the image only if both pass.

**Next steps for CD on AWS** (not built):
1. Push the image to ECR, tagged with the commit SHA.
2. Run migrations as a one-off ECS task before the rollout, never on container start (several replicas would race). Migrations follow expand-then-contract, so the old and new versions both work during a deploy.
3. Deploy to ECS with a rolling or blue/green deployment (CodeDeploy), using `/healthz` for target health. Roll back automatically on CloudWatch alarms (5xx rate, p99 latency).
4. Promote the same image from staging to production behind a manual approval.

## 9. AWS mapping

| Concern | Local today | AWS |
|---|---|---|
| Edge, TLS, throttling | Uvicorn | API Gateway (or ALB) + WAF |
| API service | Docker container | ECS on Fargate (EKS if the platform already runs it) |
| Ingest buffer | none (synchronous) | SQS standard queue, with a dead-letter queue |
| Ingest workers | none | ECS service running the same image with a consumer entrypoint |
| Database | PostgreSQL 16 in Docker | Aurora PostgreSQL, read replicas for queries, RDS Proxy |
| Migrations | `migrate` compose service | One-off ECS task in the pipeline |
| Secrets | `.env` | Secrets Manager |
| Alerting | none | Outbox -> SNS -> PagerDuty / Slack; EventBridge-scheduled Lambda for Stale sweeps |
| History archive, analytics | none | S3 (Parquet) + Athena |
| Observability | stdout logs | CloudWatch (or Prometheus/Grafana/Loki) for logs, metrics and alarms |

## 10. AI in this project

I built this with Claude Code (Claude Opus) agents. The full running log is [`docs/AI_USAGE_LOG.md`](AI_USAGE_LOG.md), and the README summarises it.

**How I validated AI-generated code.**
- **Tests before code.** The agent wrote each test before its implementation, and I reviewed the tests as the specification. An agent that writes both can make them agree on the wrong answer, so the test is the part I read most closely.
- **Checks for silent bugs, not just happy paths.** Migration parity, rebuild parity and the property tests exist because they target the mistakes generated code makes most easily. The migration-parity test failed on its first run: the model said `payload` NOT NULL, the migration allowed NULL. Nobody would have seen that by eye.
- **Real infrastructure.** Unit tests run on a fake, but the integration suite runs against real PostgreSQL in CI, and the Docker stack was run and seeded before submission.
- **Every file commented, every decision in an ADR,** so I can explain any line. That rule was mine, and it is what keeps the code mine rather than just the agent's output.

**How AI influenced the architecture.** The design came out of a structured interview: the agent turned the brief into design questions, each with a recommended answer, and I accepted, changed or rejected each one. Its strength was laying out options and costs quickly. Some decisions I changed:
- The agent proposed dropping duplicates silently. I wanted them kept as anomaly signals. My first idea was a flag column; the agent argued for a separate table, and I agreed (ADR 0004).
- The agent proposed one shared API key. I asked for per-Station keys tied to the Region registry (ADR 0003).
- The agent proposed a 5-minute clock-skew tolerance and all-or-nothing batches. I chose strict timestamps and partial batch acceptance.
- I proposed scoring as a periodic job. The agent laid out its costs (detection lag, a fleet-wide rescore spike each run). I accepted scoring on write, but required it to stay cheap at 100K Stations, and that requirement produced the stored-window design (ADR 0005).

**Trade-offs between AI assistance and manual coding.** AI made the breadth affordable: property tests, parity tests, keyset paging, a multi-stage Dockerfile and CI in about a day. By hand I would have cut several of those. The costs are real too. Generated code can look right while being subtly wrong, so verification time replaces typing time. And the more the agent writes, the more deliberate effort it takes to own the result. I kept the judgement calls manual: the scoring weights, what counts as a duplicate, what to cut. The agent made the mechanical work cheap.

## 11. Known limitations and what I cut

- **A formula quirk.** An offline report turning online can *lower* the score if its latency is very bad: availability rises, but the latency average gets much worse. It only shows with few reports in the window and extreme latency. I left it, rather than over-engineer the formula. Possible fixes are to weight latency by availability, or to make availability dominate. That is a product decision.
- **Open read endpoints, no rate limiting, static device keys.** See section 6.
- **No dashboard.** The brief makes it optional. `/stations/poor-hygiene` and `/metrics` are the data it would show.
- **No alerting or anomaly jobs.** The data they need is stored, as section 5 shows.
