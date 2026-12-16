"""Fleet metrics and the liveness/readiness probe."""

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import get_now, get_session, get_settings
from app.config import Settings
from app.services import queries

router = APIRouter(tags=["metrics"])


@router.get(
    "/api/v1/metrics",
    summary="Fleet-wide and per-Region aggregates, plus top quarantine offenders",
    response_model=queries.FleetMetrics,
)
def get_metrics(
    session: Session = Depends(get_session, scope="function"),
    now: datetime = Depends(get_now),
    settings: Settings = Depends(get_settings),
):
    return queries.fleet_metrics(
        session,
        now,
        timedelta(seconds=settings.stale_after_seconds),
        settings.anomaly_window_hours,
    )


@router.get(
    "/healthz", summary="Liveness/readiness probe (Docker, ECS, load balancer)", tags=["ops"]
)
def healthz(session: Session = Depends(get_session, scope="function")):
    # Ready means "can reach the database". If not, the orchestrator stops routing here.
    try:
        session.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse({"status": "database unavailable"}, status_code=503)
    return {"status": "ok"}
