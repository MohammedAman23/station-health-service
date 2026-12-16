"""Application factory: wires settings, database and routers into one FastAPI app.

    uvicorn app.main:app            # production / Docker: settings from the environment
    create_app(settings, clock=..)  # tests: explicit settings and a controllable clock

Swagger UI is at /docs and the OpenAPI spec at /openapi.json.
"""

from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api import metrics, reports, stations
from app.config import Settings, get_settings
from app.db.session import build_engine, build_session_factory


def _utc_now() -> datetime:
    return datetime.now(UTC)


def create_app(
    settings: Settings | None = None, clock: Callable[[], datetime] = _utc_now
) -> FastAPI:
    settings = settings or get_settings()  # invalid config fails HERE, at startup
    app = FastAPI(
        title="Station Health Service",
        version="0.1.0",
        description=(
            "Ingests EV charging Station Health Reports, scores each Station's network "
            "hygiene, and flags Poor Hygiene and Stale Stations for the NOC. "
            "Terms are defined in GLOSSARY.md; decisions in docs/adr/."
        ),
    )

    engine = build_engine(settings)
    app.state.settings = settings
    app.state.clock = clock
    app.state.session_factory = build_session_factory(engine)

    @app.middleware("http")
    async def limit_body_size(request: Request, call_next):
        """Refuse oversized bodies before reading them (cheap protection against huge
        uploads). Covers requests that declare Content-Length; at scale the API gateway
        enforces a hard payload limit for all requests."""
        length = request.headers.get("content-length")
        if length is not None and length.isdigit() and int(length) > settings.max_body_bytes:
            return JSONResponse(
                {"detail": f"body exceeds {settings.max_body_bytes} bytes"}, status_code=413
            )
        return await call_next(request)

    app.include_router(reports.router)
    app.include_router(stations.router)
    app.include_router(metrics.router)
    return app


def __getattr__(name: str):
    # `uvicorn app.main:app` looks up `app` here; building it lazily means importing this
    # module (e.g. in tests) does not require production environment variables.
    if name == "app":
        return create_app()
    raise AttributeError(name)
