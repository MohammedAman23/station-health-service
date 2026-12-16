"""Station provisioning and authentication (ADR 0003).

Provisioning creates the registry row (with its Region) and an empty state row, and returns
a freshly generated Station Key exactly once. Only the key's SHA-256 hash is stored.

Why SHA-256 and not bcrypt/argon2: those are deliberately slow to protect weak, human-chosen
passwords from brute force. Station Keys are 32 random bytes (256 bits of entropy), which
cannot be brute-forced, so a fast hash is correct here and keeps per-request auth cheap.
"""

import hashlib
import secrets
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import StationRow, StationStateRow


class StationAlreadyExists(Exception):
    pass


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def provision_station(session: Session, station_id: str, region: str, now: datetime) -> str:
    """Register a Station and return its new Station Key (shown once, never retrievable)."""
    if session.get(StationRow, station_id) is not None:
        raise StationAlreadyExists(station_id)

    key = secrets.token_urlsafe(32)  # 256 bits from the OS CSPRNG
    session.add(
        StationRow(station_id=station_id, region=region, key_hash=hash_key(key), created_at=now)
    )
    # The state row exists from day one: ingest locks it, and Stale detection can flag a
    # Station that was provisioned but never reported.
    session.add(
        StationStateRow(station_id=station_id, score_window=[], is_poor=False, updated_at=now)
    )
    try:
        session.flush()  # surface constraint errors here, inside the caller's transaction
    except IntegrityError:
        # Lost a race: another request provisioned the same station_id between our check
        # above and this INSERT. Same answer as the check (409), not a 500. The caller's
        # transaction is rolled back when the error propagates.
        raise StationAlreadyExists(station_id) from None
    return key


def authenticate_station(session: Session, key: str) -> str | None:
    """The Station ID that owns this key, or None.

    The lookup is by hash on a unique index. Because we compare hashes of a high-entropy
    secret, a timing difference reveals nothing useful about the key itself.
    """
    return session.execute(
        select(StationRow.station_id).where(StationRow.key_hash == hash_key(key))
    ).scalar_one_or_none()
