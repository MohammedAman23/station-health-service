"""The migrations must produce exactly the schema the models describe.

Without this, someone can change models.py, forget the migration, and every test that uses
create_all() would still pass while production breaks on deploy.
"""

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from app.db.models import Base


def test_migrated_schema_matches_the_models(engine):
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], f"models and migrations differ: {diff}"
