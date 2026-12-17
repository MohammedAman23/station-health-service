# Station Health Service: design

A small service that ingests Health Reports from EV charging Stations, keeps a Hygiene Score per Station, and tells a NOC which Stations need attention. Terms are defined in [`GLOSSARY.md`](../GLOSSARY.md); the six main decisions have ADRs in [`docs/adr`](adr).

## 1. High-level architecture

```
Station  -- X-Station-Key --> POST /api/v1/health-reports[/batch] --+
Operator -- X-Admin-Key   --> POST /api/v1/stations                 +--> FastAPI service --> PostgreSQL 16
NOC      --------------------> GET  /api/v1/stations/..., /metrics --+    api/ -> services/ -> domain/, db/
```

One service owns the Station Health context and its data ([ADR 0006](adr/0006-one-microservice-for-the-station-health-context.md)). `domain/` is pure Python (report contract, formula, window). `services/ingest.py` is the **single write seam**: it takes a Station ID, raw items, a clock and a repository interface, and knows nothing about HTTP, so an SQS consumer can call it unchanged later. Endpoints use synchronous SQLAlchemy, since each request is a few short queries ([ADR 0002](adr/0002-synchronous-sqlalchemy-over-async.md)), and ingest has no queue yet, since its value only shows under load ([ADR 0001](adr/0001-synchronous-ingest-shaped-for-a-queue.md)).

**One request:** authenticate the key -> lock this Station's `station_state` row -> classify each item (accepted, or one of six quarantine reasons) -> one primary-key lookup for duplicates -> insert reports and quarantined items -> merge into the stored 20-report window and rescore once -> update `last_seen_at` -> commit, *before* the response is sent.

**Hygiene Score** (0 to 100, over the last 20 reports):

```
score = 100 * (0.5 * availability + 0.3 * latency_factor + 0.2 * error_factor)
availability   = share of reports that are "online"
latency_factor = 1.0 at <= 200 ms average latency of ONLINE reports, linear to 0.0 at 1000 ms
error_factor   = 1 - average error_count / 10, clamped to [0, 1]
Poor Hygiene   = score < 60, or Stale (no authenticated request for 15 minutes)
```

Availability weighs most (an offline charger strands a driver), then latency (slow, but working), then errors (the noisiest signal). The API returns every factor, so an operator sees *why* a Station is poor. Weights and limits are environment variables, checked at startup.

## 2. Data model and schema

| Table | Holds | Key and indexes |
|---|---|---|
| `stations` | Registry: who may report, and their Region (master data, never taken from a report, [ADR 0003](adr/0003-provisioned-stations-with-per-station-keys.md)) | PK `station_id`; unique `key_hash` (SHA-256; the key is never stored) |
| `health_reports` | Accepted reports only: the history and source of truth | PK `(station_id, ts)`: the idempotency rule, and partition-ready by `ts` |
| `station_state` | One row per Station: latest report, `last_seen_at`, the 20-report `score_window` (JSONB), score, factors, `is_poor` | PK `station_id`; `last_seen_at`; partial index on poor rows |
| `quarantined_reports` | Every rejected item from an authenticated Station, with reason and raw payload ([ADR 0004](adr/0004-quarantine-table-instead-of-flag-column.md)) | `(station_id, received_at)` |

- **Rejects get their own table, not a flag column.** With a flag, every query needs `WHERE NOT is_duplicate`, and forgetting it once silently skews scores. Rejects are kept because they are anomaly signals (firmware bugs, retry storms, spoofing, clock drift).
- **The window is stored on the state row** ([ADR 0005](adr/0005-score-on-write-with-stored-window.md)), so scoring never reads history and ingest cost does not grow with it. The price is a second copy of the window. `rebuild_state()` regenerates it from history, and a parity test keeps both paths equal. A changed formula setting applies to each Station at its next accepted report; rescoring the whole fleet at once would loop `rebuild_state()` over Stations (not built).

## 3. API design

Business endpoints are under `/api/v1`. The OpenAPI spec is at `/openapi.json` (Swagger UI at `/docs`), and `/healthz` is at the root.

| Endpoint | Auth | Behaviour |
|---|---|---|
| `POST /stations` | admin key | Provision a Station and return its key once (409 if it exists) |
| `POST /health-reports` | station key | 201 accepted; 200 exact duplicate (a retry is a success); 409 same timestamp, different content; 403 another Station's report; 422 invalid, future or pre-2020 timestamp; 401 bad key; 413 over 1 MB |
| `POST /health-reports/batch` | station key | Up to 500 reports from one Station (backlog flush); partial acceptance with per-reason counts |
| `GET /stations/{id}/health` | none (section 6) | Latest report, score breakdown, Stale flag, recent rejects |
| `GET /stations/poor-hygiene` | none | Stale first, then lowest score; keyset paging, fast at any depth (a Station whose score changes between requests can move pages) |
| `GET /metrics` | none | Fleet and per-Region counts, average score and latency, top rejecting Stations (24 h) |

- **First write wins** on `(station_id, timestamp)`, which also makes at-least-once queue delivery safe later.
- **Every rejected item from an authenticated Station is quarantined,** whatever its status code. Unauthenticated requests store nothing.
- **Strict input:** no type coercion, timezones required, unknown fields ignored (a firmware update cannot break ingest), and values the database cannot store (above 32-bit, NaN, NUL) rejected as invalid.
- **No future timestamps, no tolerance:** a fast clock lands in quarantine instead of vanishing. Station clocks (NTP) are an operational dependency.

## 4. Scaling to 100K+ Stations

Assuming **one report per Station per minute** (the brief gives no rate): about 1,700 reports/s and 144M rows (roughly 20 to 25 GB) a day. Per-report cost is already constant, locks are per Station, and queries never read history. **What breaks first is write throughput on one PostgreSQL primary.** In order:

1. **Queue the writes:** API Gateway -> SQS -> ECS consumers calling the same `ingest()` in batches. The edge answers 202, so rejection outcomes move from the response to quarantine and metrics (a versioned `/api/v2` change). A standard queue suffices: ingest is idempotent, and the window merge sorts by report time.
2. **Partition `health_reports` by day** (`ts` is already in the key), keep 30 to 90 days hot, archive to S3 as Parquet.
3. **Hourly per-Station roll-ups** for trends, instead of queries over raw rows.
4. **RDS Proxy** for connections, and read replicas for the query endpoints.

Known limits: the poor list scans `station_state` for `is_poor OR Stale` (cheap at 100K rows; at millions the Stale sweeper would store a flag so an index serves it), and a site gateway reporting for many Stations would need a second identity type.

## 5. Extensions

**Proactive alerting:**

- **Transitions, not states:** when `is_poor` flips, write an **outbox** row in the same transaction, relayed to SNS, then PagerDuty or Slack. No alert is lost or sent for a rolled-back write.
- **Hysteresis** (poor below 60, clear above 65), so a Station hovering at 60 does not page repeatedly.
- **Stale needs a clock, not a write.** An EventBridge-scheduled Lambda finds Stations that just went silent and alerts once per silence.
- **Grouping:** 500 Stations going Stale in one Region is one incident, not 500 pages.

**Anomaly detection,** as periodic jobs over signals already stored:

- **Firmware correlation:** one `latest_firmware` version over-represented among poor Stations is the classic bad-rollout signal, and a single query today.
- **Per-Station baselines** from the roll-ups, and **quarantine spikes** (conflicts, future timestamps: firmware bugs, clock drift or a cloned key).

**Multi-region redundancy:** Regions are master data, so **cells** fit: each geography runs a full stack (API, queue, consumers, Aurora) in its own AWS region, and Stations are routed to their home cell. A cell failure hits one geography. Aurora Global Database gives each cell a promotable replica in a second AWS region (RPO seconds, RTO minutes); idempotent ingest makes failover retries safe. The fleet view aggregates cells read-only.

## 6. Security

**In the code:**

- **Per-Station keys:** 32 random bytes, stored only as a SHA-256 hash (a slow hash is unnecessary for random keys). Wrong keys get 401 and store nothing; another Station's report gets 403.
- **Admin key** required at startup (16+ characters), compared in constant time.
- **Limits:** 1 MB body (when declared), 500 items per batch, strict types, bound SQL parameters, non-root container.

**What remains, and the production answer:**

- **A leaked Station key** can forge *healthy* reports for that Station and mask an outage, or flood quarantine. Answer: per-Station rate limits at API Gateway, the quarantine-spike alert, key rotation by re-provisioning, and later mTLS device certificates (for example AWS IoT Core). Auth is one FastAPI dependency, so ingest logic does not change.
- **The read endpoints are open** for the demo; in production, SSO (OIDC) at the gateway with read and admin roles, plus the standard TLS, Secrets Manager and private subnets.

## 7. Testing strategy

There are 108 tests at 97% coverage on PostgreSQL. CI fails below 90%.

- **Unit (65):** scoring, the window and the ingest rules, on an **in-memory fake repository** behind the real interface (mocks of the SQLAlchemy session would couple tests to queries). Hypothesis checks that worse latency or more errors never raises the score.
- **Integration (43):** the HTTP API against a real database (SQLite locally, PostgreSQL 16 in CI).
- **Safety nets for silent bugs:**
  - models match the migrations;
  - incremental state equals a rebuild from history;
  - the same report sent twice at once is accepted exactly once (PostgreSQL row locks);
  - a failed commit is never answered with 201;
  - values PostgreSQL rejects are quarantined, not crashed on.

Not yet covered: a load test (k6 or Locust).

## 8. CI/CD and AWS mapping

**Built** (green on GitHub Actions): `lint` (ruff) and `test` (the full suite on a PostgreSQL 16 service container, with the coverage floor) run in parallel on every push, then `docker` builds the image.

**Next:** push to ECR by commit SHA; run migrations as a one-off ECS task before rollout (expand-then-contract, never on container start); blue/green ECS deploy on `/healthz`, rolling back on CloudWatch alarms (5xx, p99); manual approval from staging to production.

| Concern | Today | AWS |
|---|---|---|
| Edge, TLS, throttling | Uvicorn | API Gateway or ALB, plus WAF |
| API and ingest workers | Docker | ECS on Fargate (or EKS), one image |
| Ingest buffer | synchronous | SQS standard queue with a dead-letter queue |
| Database | PostgreSQL 16 | Aurora PostgreSQL, read replicas, RDS Proxy |
| Alerting, sweeps | none | Outbox -> SNS; EventBridge + Lambda |

## 9. AI in this project

I built this with Claude Code (Claude Opus). The running log is [`docs/AI_USAGE_LOG.md`](AI_USAGE_LOG.md).

**Validating AI-generated code:**

- **Tests first.** The agent wrote each test before its code, and I reviewed the tests as the specification. An agent writing both can make them agree on the wrong answer.
- **Checks aimed at silent bugs.** The parity tests and property tests above. The migration-parity test failed on its first run: NOT NULL in the model, nullable in the migration.
- **Real infrastructure, then independent review.** PostgreSQL in CI and a Docker run on a second machine. A separate AI code-review pass found six bugs the happy-path tests missed (a commit after the response was sent; values that crashed PostgreSQL writes), and a second pass on those fixes found two more. Each got a test that fails without its fix; the PostgreSQL-only ones were also reproduced on the live stack.

**How AI influenced the architecture.** The design came from a structured interview (`grill-with-docs`): the agent turned the brief into questions with recommended answers, and I accepted, changed or rejected each one. Where I changed its proposal:

- **Duplicates:** it proposed silent drops; I kept them as signals. I suggested a flag column, it argued for a separate table, and I agreed (ADR 0004).
- **Identity:** it proposed one shared key; I required per-Station keys tied to the Region registry (ADR 0003).
- **Strictness:** it proposed a 5-minute clock tolerance and all-or-nothing batches; I chose strict timestamps and partial acceptance.
- **Scoring cadence:** I proposed a periodic job; it showed the costs (detection lag, rescore spikes). I accepted scoring on write on condition it stays cheap at 100K Stations, which produced the stored window (ADR 0005).

**Trade-offs.** AI made the breadth affordable in about a day (property and parity tests, keyset paging, CI); by hand I would have cut several. The cost: generated code can look right while being subtly wrong, so verification replaces typing, and ownership takes deliberate effort (comments in every file, an ADR per main decision). The judgement calls stayed mine: the scoring weights (proposed by the agent, settled after I challenged them), what counts as a duplicate, and what to cut.

## 10. Known limitations and what I cut

- **A formula quirk:** an offline report turning online can *lower* the score if its latency is far above the Station's other online reports (from about 1.5 s at defaults). With a full window the drop is small (97.50 to 97.37 in one case); with few reports it can be large. I left it rather than complicate the formula; the fix (weight latency by availability, or let availability dominate) is a product decision.
- **Stale means silent, not broken:** a Station sending only rejected reports stays "alive" with a frozen score; the quarantine-spike alert catches it.
- **Not built:** everything marked as next steps above, and the optional dashboard.
