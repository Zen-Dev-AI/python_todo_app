"""one active parse per document

Revision ID: 3f9c2a1d7b4e
Revises: 596eccf4fb19
Create Date: 2026-12-21 17:00:00+00:00

A dead document can now be parsed again by uploading it again; this index
makes "one active parse per document" a database rule, like the one for syncs.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3f9c2a1d7b4e"
down_revision: str | None = "596eccf4fb19"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTIVE = "status IN ('pending', 'queued', 'running')"


def upgrade() -> None:
    # CONCURRENTLY: no write lock on import_jobs (see 7738d27283c6).
    with op.get_context().autocommit_block():
        op.create_index(
            "uq_import_jobs_active_document_id",
            "import_jobs",
            ["document_id"],
            unique=True,
            postgresql_where=sa.text(f"document_id IS NOT NULL AND {ACTIVE}"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            "uq_import_jobs_active_document_id",
            table_name="import_jobs",
            postgresql_concurrently=True,
            if_exists=True,
        )
