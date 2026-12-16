"""Ingest endpoints: one report, or a batch from one Station (e.g. a backlog flush).

Both endpoints take the body as raw JSON and hand it to the ingest service, instead of
letting FastAPI validate it into a model first. Reason: if FastAPI rejected an invalid
report, it would answer 422 before our code ran and the report would never reach
quarantine. Validation happens once, in the service, for every entry point. The request
schema is still published in the OpenAPI spec through `openapi_extra`.
"""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_now, get_session, get_settings, require_station
from app.config import Settings
from app.db.sql_repository import SqlIngestRepository
from app.domain.reports import HealthReport, QuarantineReason
from app.services.ingest import ingest

router = APIRouter(prefix="/api/v1/health-reports", tags=["ingest"])

REPORT_SCHEMA = HealthReport.model_json_schema()


class IngestStatus(BaseModel):
    status: str  # "accepted" or a quarantine reason
    detail: str | None = None


class BatchError(BaseModel):
    index: int  # position in the request's "reports" array
    reason: str
    detail: str | None


class BatchResult(BaseModel):
    accepted: int
    rejected: dict[str, int]  # a count for every reason, zeros included
    errors: list[BatchError]  # everything the client should fix (exact duplicates excluded)


# How each single-report outcome maps to HTTP (decided in design rounds 2 and 3).
SINGLE_STATUS = {
    None: status.HTTP_201_CREATED,
    QuarantineReason.DUPLICATE: status.HTTP_200_OK,  # a retry is a success
    QuarantineReason.CONFLICTING_DUPLICATE: status.HTTP_409_CONFLICT,  # retrying won't help
    QuarantineReason.INVALID: status.HTTP_422_UNPROCESSABLE_CONTENT,
    QuarantineReason.FUTURE_TIMESTAMP: status.HTTP_422_UNPROCESSABLE_CONTENT,
    QuarantineReason.IMPLAUSIBLE_TIMESTAMP: status.HTTP_422_UNPROCESSABLE_CONTENT,
    QuarantineReason.STATION_MISMATCH: status.HTTP_403_FORBIDDEN,  # key can't speak for them
}


def _run(session: Session, station_id: str, items: list[Any], now: datetime, settings: Settings):
    return ingest(
        SqlIngestRepository(session, now),
        station_id=station_id,
        items=items,
        now=now,
        scoring=settings.scoring(),
        timestamp_floor=settings.timestamp_floor,
    )


@router.post(
    "",
    summary="Ingest one Health Report",
    response_model=IngestStatus,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": IngestStatus, "description": "Exact duplicate of a stored report"},
        401: {"description": "Missing or unknown Station Key"},
        403: {"model": IngestStatus, "description": "Report is for a different Station"},
        409: {"model": IngestStatus, "description": "Same timestamp, different content"},
        413: {"description": "Body larger than MAX_BODY_BYTES"},
        422: {"model": IngestStatus, "description": "Invalid, future or implausible report"},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": REPORT_SCHEMA}},
        }
    },
)
def post_report(
    payload: Any = Body(...),
    station_id: str = Depends(require_station),
    session: Session = Depends(get_session, scope="function"),
    now: datetime = Depends(get_now),
    settings: Settings = Depends(get_settings),
):
    outcome = _run(session, station_id, [payload], now, settings).outcomes[0]
    body = IngestStatus(
        status=outcome.reason.value if outcome.reason else "accepted", detail=outcome.detail
    )
    # Returned, not raised: the quarantine row written above must be committed (see deps.py).
    return JSONResponse(body.model_dump(), status_code=SINGLE_STATUS[outcome.reason])


@router.post(
    "/batch",
    summary="Ingest up to BATCH_MAX Health Reports from one Station",
    response_model=BatchResult,
    responses={
        401: {"description": "Missing or unknown Station Key"},
        413: {"description": "Body larger than MAX_BODY_BYTES"},
        422: {
            "description": "Envelope invalid: not an object with a non-empty 'reports' list, "
            "or more than BATCH_MAX reports. Nothing is stored."
        },
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["reports"],
                        "properties": {
                            "reports": {"type": "array", "minItems": 1, "items": REPORT_SCHEMA}
                        },
                    }
                }
            },
        }
    },
)
def post_batch(
    payload: Any = Body(...),
    station_id: str = Depends(require_station),
    session: Session = Depends(get_session, scope="function"),
    now: datetime = Depends(get_now),
    settings: Settings = Depends(get_settings),
):
    # Envelope problems reject the whole request: there are no items we could judge one by one.
    reports = payload.get("reports") if isinstance(payload, dict) else None
    if not isinstance(reports, list) or not reports:
        return JSONResponse(
            {"detail": "body must be an object with a non-empty 'reports' list"},
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    if len(reports) > settings.batch_max:
        return JSONResponse(
            {"detail": f"at most {settings.batch_max} reports per batch, got {len(reports)}"},
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )

    # Per-item problems never fail the batch (R2-Q10): valid reports are kept, the rest are
    # quarantined and listed by index so the Station can fix and resend just those.
    result = _run(session, station_id, reports, now, settings)
    return BatchResult(
        accepted=result.accepted,
        rejected=result.rejected,
        errors=[
            BatchError(index=e.index, reason=e.reason.value, detail=e.detail) for e in result.errors
        ],
    )
