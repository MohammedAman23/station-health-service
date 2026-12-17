"""FastAPI dependencies: settings, clock, per-request DB session, and the two auth checks."""

import hmac
from collections.abc import Callable, Iterator
from datetime import datetime

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy.orm import Session

from app.config import Settings
from app.services.stations import authenticate_station

# Declared as security schemes so Swagger UI shows an "Authorize" button for each.
# auto_error=False: we raise our own 401 with a clear message instead of FastAPI's 403.
# Each needs its own scheme_name: the default name is shared, and the second would overwrite
# the first in the OpenAPI spec, leaving Swagger with no way to send X-Station-Key.
admin_key_header = APIKeyHeader(
    name="X-Admin-Key",
    scheme_name="AdminKey",
    auto_error=False,
    description="Operator key for provisioning Stations.",
)
station_key_header = APIKeyHeader(
    name="X-Station-Key",
    scheme_name="StationKey",
    auto_error=False,
    description="The reporting Station's own key, returned once by POST /api/v1/stations.",
)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_now(request: Request) -> datetime:
    """Current time from the app's injected clock (real time in production, fixed in tests).
    Read once per request, so every item in a batch is judged against the same instant."""
    clock: Callable[[], datetime] = request.app.state.clock
    return clock()


def get_session(request: Request) -> Iterator[Session]:
    """One transaction per request: commit if the handler returns, roll back if it raises.

    Every use is declared `Depends(get_session, scope="function")`. With FastAPI's default
    ("request") scope, the code after `yield` runs only AFTER the response has been sent, so
    a failed commit could follow a 201 the client already received: the report is lost and
    the Station never retries. "function" scope commits before the response goes out, so
    the status code a client sees always matches what was saved. All declarations must be
    identical, so one request shares one session (and one transaction).

    Handlers that must answer with an error status but still keep their writes (an invalid
    report is answered with 422, but its quarantine row must be saved) RETURN an error
    response instead of raising, so this commit still happens.
    """
    session: Session = request.app.state.session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def require_admin(
    key: str | None = Security(admin_key_header), settings: Settings = Depends(get_settings)
) -> None:
    # compare_digest takes the same time whether the first or the last character differs,
    # so response timing does not leak how much of a guessed key was right.
    if key is None or not hmac.compare_digest(key.encode(), settings.admin_api_key.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or invalid X-Admin-Key")


def require_station(
    key: str | None = Security(station_key_header),
    session: Session = Depends(get_session, scope="function"),
) -> str:
    """The Station ID that owns the presented key. Unknown keys get 401 and nothing is stored."""
    station_id = authenticate_station(session, key) if key else None
    if station_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or invalid X-Station-Key")
    return station_id
