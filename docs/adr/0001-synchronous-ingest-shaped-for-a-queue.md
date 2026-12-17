# Synchronous ingest now, shaped so a queue can replace the HTTP path later

The service writes each Health Report to PostgreSQL inside the HTTP request. All ingest logic (validate, store, rescore) sits behind one service function that takes raw report items and a repository interface and knows nothing about HTTP. At 100K+ Stations, the plan is API Gateway/ALB -> SQS -> ECS consumers -> Aurora PostgreSQL, and the consumer calls that same function unchanged. We chose synchronous for now because the brief asks for a small service and a reviewer must be able to run it with one `docker compose up`. A queue would add a broker, a worker process and eventual-consistency semantics that would cost more to build and test than they would show.

## Considered Options

- **Queue in the take-home (SQS via LocalStack, or Redis + Celery).** Rejected: it doubles the moving parts, and integration tests would need the broker as well. A queue's value (absorbing bursts, retrying, isolating slow database writes) only appears under load we cannot demonstrate locally.
- **Async FastAPI writing to the database in the background (fire and forget).** Rejected: a 202 response with no durable buffer loses reports on crash. That is worse than either honest option.

## Consequences

- Today the client gets a definite answer (accepted, duplicate, rejected) in the response. Behind a queue the edge can only say "received" (202), and duplicate or validation outcomes move to the Quarantine table and to metrics. The API contract will change at that point, and the design doc calls this out.
- Ingest throughput is capped by the database's write latency per request. The batch endpoint is the mitigation until the queue exists.
- The scaled path relies on idempotency on `(station_id, timestamp)`. That idempotency already exists, so at-least-once delivery from SQS is safe.
