"""Alembic environment: runs migrations with a synchronous psycopg connection.

The URL comes from the app's settings (``TODO_DATABASE_URL``), so migrations
always target the same database as the app.
"""

from alembic import context
from sqlalchemy import create_engine, pool

from todo_app.adapters.db.tables import Base
from todo_app.config import get_settings

target_metadata = Base.metadata


def run_offline() -> None:
    context.configure(
        url=get_settings().database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    url = context.config.attributes.get("database_url") or get_settings().database_url
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        # Several app replicas may start at once: an advisory lock makes
        # concurrent `migrate` runs take turns. Session-level (not _xact_), so
        # it is still held when a migration commits early to run
        # CREATE INDEX CONCURRENTLY in an autocommit block.
        connection.exec_driver_sql("SELECT pg_advisory_lock(72061)")
        connection.commit()
        try:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
                transaction_per_migration=True,
            )
            with context.begin_transaction():
                context.run_migrations()
        finally:
            connection.exec_driver_sql("SELECT pg_advisory_unlock(72061)")
            connection.commit()


if context.is_offline_mode():
    run_offline()
else:
    run_online()
