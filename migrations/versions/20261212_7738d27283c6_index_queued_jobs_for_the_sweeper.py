"""index queued jobs for the sweeper

Revision ID: 7738d27283c6
Revises: 70cb2b73a1c9
Create Date: 2026-12-12 18:58:44.431951+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7738d27283c6"
down_revision: str | None = "70cb2b73a1c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# A plain CREATE INDEX blocks every write to import_jobs until it finishes.
# CONCURRENTLY doesn't, but it can't run inside a transaction: hence the
# autocommit block, and IF NOT EXISTS so a half-finished run can be repeated.


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "ix_import_jobs_queued_updated_at",
            "import_jobs",
            ["updated_at"],
            unique=False,
            postgresql_where=sa.text("status = 'queued'"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "ix_import_jobs_queued_updated_at",
            table_name="import_jobs",
            postgresql_concurrently=True,
            if_exists=True,
        )
