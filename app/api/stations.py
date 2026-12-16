"""Station endpoints: provisioning (admin), per-Station health, and the Poor Hygiene list."""

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import get_now, get_session, get_settings, require_admin
from app.config import Settings
from app.domain.reports import StationId
from app.services import queries
from app.services.stations import StationAlreadyExists, provision_station

router = APIRouter(prefix="/api/v1/stations", tags=["stations"])


class ProvisionRequest(BaseModel):
    station_id: StationId
    region: str = Field(min_length=1, max_length=64)


class ProvisionResponse(BaseModel):
    station_id: str
    region: str
    # Shown exactly once. Only its hash is stored, so a lost key means re-provisioning.
    station_key: str


@router.post(
    "",
    summary="Provision a Station and issue its Station Key (admin)",
    status_code=status.HTTP_201_CREATED,
    response_model=ProvisionResponse,
    dependencies=[Depends(require_admin)],
    responses={
        401: {"description": "Missing or invalid X-Admin-Key"},
        409: {"description": "Station already provisioned"},
    },
)
def create_station(
    body: ProvisionRequest,
    session: Session = Depends(get_session, scope="function"),
    now: datetime = Depends(get_now),
):
    try:
        key = provision_station(session, body.station_id, body.region, now)
    except StationAlreadyExists:
        raise HTTPException(status.HTTP_409_CONFLICT, "station already provisioned") from None
    return ProvisionResponse(station_id=body.station_id, region=body.region, station_key=key)


# Declared before /{station_id}/health only for readability; the paths cannot collide.
@router.get(
    "/poor-hygiene",
    summary="Stations with Poor Hygiene: Stale first, then lowest score",
    response_model=queries.PoorStationsPage,
    responses={422: {"description": "Invalid cursor or limit"}},
)
def list_poor_stations(
    limit: int = Query(50, ge=1, le=500),
    cursor: str | None = Query(None, description="next_cursor from the previous page"),
    session: Session = Depends(get_session, scope="function"),
    now: datetime = Depends(get_now),
    settings: Settings = Depends(get_settings),
):
    try:
        return queries.poor_stations(
            session, now, timedelta(seconds=settings.stale_after_seconds), limit, cursor
        )
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "invalid cursor") from None


@router.get(
    "/{station_id}/health",
    summary="Latest health status, Hygiene Score breakdown and recent anomalies of one Station",
    response_model=queries.StationHealth,
    responses={404: {"description": "Unknown Station"}},
)
def get_station_health(
    station_id: str,
    session: Session = Depends(get_session, scope="function"),
    now: datetime = Depends(get_now),
    settings: Settings = Depends(get_settings),
):
    health = queries.station_health(
        session,
        station_id,
        now,
        timedelta(seconds=settings.stale_after_seconds),
        settings.anomaly_window_hours,
    )
    if health is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown station")
    return health
