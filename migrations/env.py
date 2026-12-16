"""Alembic environment: how migrations connect to the database.

URL precedence: an explicit sqlalchemy.url (set by the test fixtures) wins. Otherwise the
URL is resolved exactly as the app resolves it: the DATABASE_URL environment variable
(Docker, CI), then a local .env file, then the SQLite default.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

from app.config import database_url_for_migrations
from app.db.models import Base

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# Models' metadata, so `alembic revision --autogenerate` can diff models against the DB.
target_metadata = Base.metadata


def _url() -> str:
    return config.get_main_option("sqlalchemy.url") or database_url_for_migrations()


def run_migrations_offline() -> None:
    """`alembic upgrade head --sql`: print the SQL instead of running it (for DBA review)."""
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url())
    with engine.connect() as connection:
        # render_as_batch: SQLite can't ALTER most things, so Alembic rebuilds the table
        # instead. It is a no-op on PostgreSQL.
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=connection.dialect.name == "sqlite",
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
