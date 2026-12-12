"""schedule syncs by last attempt

Revision ID: 596eccf4fb19
Revises: 7738d27283c6
Create Date: 2026-12-12 19:25:15.175129+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "596eccf4fb19"
down_revision: str | None = "7738d27283c6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# `sources` has one row per repository, so plain (locking) DDL is fine here,
# unlike the concurrent index on import_jobs in the previous migration.


def upgrade() -> None:
    op.add_column(
        "sources",
        sa.Column("last_attempted_at", sa.DateTime(timezone=True), nullable=True),
    )
    # Keep everyone's place in the schedule: without this, every source would
    # look never-attempted and be due at the same minute after the deploy.
    op.execute("UPDATE sources SET last_attempted_at = last_synced_at")
    op.drop_index(
        op.f("ix_sources_last_synced_at"),
        table_name="sources",
        postgresql_where="enabled",
    )
    op.create_index(
        "ix_sources_last_attempted_at",
        "sources",
        ["last_attempted_at"],
        unique=False,
        postgresql_where=sa.text("enabled"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_sources_last_attempted_at",
        table_name="sources",
        postgresql_where=sa.text("enabled"),
    )
    op.create_index(
        op.f("ix_sources_last_synced_at"),
        "sources",
        ["last_synced_at"],
        unique=False,
        postgresql_where="enabled",
    )
    op.drop_column("sources", "last_attempted_at")
