"""Engine and session factory, configured from Settings.

One engine (and so one connection pool) per process. Each request gets its own Session,
and therefore its own transaction (see app/api/deps.py).
"""

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings


def build_engine(settings: Settings) -> Engine:
    url = settings.database_url

    if url.startswith("sqlite"):
        kwargs: dict = {
            # FastAPI runs sync endpoints in a thread pool, so connections cross threads.
            "connect_args": {"check_same_thread": False},
        }
        if ":memory:" in url or url in ("sqlite://", "sqlite:///"):
            # An in-memory database exists per connection; StaticPool shares a single one.
            kwargs["poolclass"] = StaticPool
        engine = create_engine(url, echo=settings.db_echo, **kwargs)

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):
            # SQLite ignores foreign keys unless asked, per connection. Turn them on so local
            # tests enforce the same constraints PostgreSQL does.
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        return engine

    # PostgreSQL: a bounded pool, and a server-side statement timeout so one runaway query
    # cannot hold row locks (and block that Station's ingest) indefinitely.
    return create_engine(
        url,
        echo=settings.db_echo,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_seconds,
        pool_recycle=settings.db_pool_recycle_seconds,
        pool_pre_ping=True,  # detect connections dropped by the network before using them
        connect_args={"options": f"-c statement_timeout={settings.db_statement_timeout_ms}"},
    )


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    # expire_on_commit=False: response models can still read attributes after commit.
    return sessionmaker(bind=engine, expire_on_commit=False)
