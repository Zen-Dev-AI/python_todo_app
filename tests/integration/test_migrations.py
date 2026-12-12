"""Migrations: every revision upgrades and downgrades cleanly, and the models
match the migrated schema (no forgotten migration)."""

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from tests.integration.conftest import alembic_config
from todo_app.adapters.db.tables import Base


@pytest.fixture
def scratch_db(migrated: str) -> str:
    """A separate database, so downgrading doesn't disturb other tests."""
    admin = create_engine(migrated, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.exec_driver_sql("DROP DATABASE IF EXISTS migrations_test")
        conn.exec_driver_sql("CREATE DATABASE migrations_test")
    admin.dispose()
    return migrated.rsplit("/", 1)[0] + "/migrations_test"


def test_upgrade_downgrade_upgrade(scratch_db: str) -> None:
    config = alembic_config(scratch_db)
    command.upgrade(config, "head")
    command.downgrade(config, "base")
    engine = create_engine(scratch_db)
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    command.upgrade(config, "head")
    assert "tasks" in inspect(engine).get_table_names()
    engine.dispose()


def test_models_match_migrations(migrated: str) -> None:
    engine = create_engine(migrated)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == [], (
        f"models and migrations differ; run alembic revision --autogenerate: {diff}"
    )
