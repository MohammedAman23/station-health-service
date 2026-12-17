# One microservice owns the whole Station Health context

Ingest, scoring and the query APIs ship as one deployable service with its own database. This is what the brief asks for ("a small Python microservice"). It is also the correct boundary: a microservice is drawn around a bounded context that owns its data, not around individual endpoints. Station Health is one context with one vocabulary (see `GLOSSARY.md`), and its write and read sides share one model.

The service follows the usual microservice properties:
- It is the only writer and reader of its schema. Other systems integrate through its versioned API (`/api/v1`, documented by OpenAPI), never through its tables.
- Processes are stateless, so instances scale horizontally behind a load balancer.
- All configuration comes from environment variables, and invalid config stops startup.
- It exposes a `/healthz` probe for the orchestrator (Docker, ECS).

## Considered Options

- **Separate ingest and query services over a shared database.** Rejected: two services sharing one database is a distributed monolith. They must deploy in lockstep for every schema change and still fail together, so the split buys no independence.
- **Separate ingest and query services, each with its own store, linked by events.** This is the right shape only when the read side needs a different store or scales very differently. Neither is true yet, and the split would add eventual consistency to every read.

## Consequences

- The internal layering keeps a later split cheap. `services/ingest.py` is the write seam, and `services/queries.py` and `station_state` are the read model. The first split at scale is an **ingest worker**: the same codebase and image, with a different entrypoint consuming SQS (ADR 0001). The HTTP tier then becomes read-mostly and can point its queries at read replicas.
- Ingest persistence sits behind a repository interface. The ingest logic depends on that interface, not on SQLAlchemy; the read side is plain SQL by nature and is tested against a real database. Unit tests use an in-memory fake repository with test data and no database. Integration tests use a real database (SQLite locally, PostgreSQL in CI), so the SQL, constraints and transactions are tested for real.
