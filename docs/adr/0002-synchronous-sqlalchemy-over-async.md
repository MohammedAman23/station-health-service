# Synchronous SQLAlchemy despite FastAPI being async-capable

We use synchronous SQLAlchemy 2.0 with psycopg 3, and plain `def` endpoints that FastAPI runs in its thread pool. Every endpoint is a few short database round trips with no fan-out to other services, so async would buy little concurrency at this size. It would cost an async driver, async test fixtures, and a harder SQLite story for fast unit tests. A reader who sees FastAPI will expect `async def` everywhere, which is why this is recorded.

## Considered Options

- **Async SQLAlchemy + asyncpg.** To revisit if the service starts calling slow external dependencies per request, or if thread-pool size becomes the bottleneck. At scale, ingest moves to queue consumers anyway (ADR 0001), so the HTTP tier stays read-mostly.
