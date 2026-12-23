"""forget stored etags

Revision ID: c4a7d2e95b18
Revises: 8d1e6b0c5a92
Create Date: 2026-12-23 12:00:00+00:00

A sync used to save page 1's ETag even when there were more pages. A source
whose page 1 never changes (100+ pull requests after its last issue) then got
304 forever, and would keep getting it after the code fix, because the bad ETag
is stored. Without one, the next sync reads normally and moves the cursor. The
cost is one unconditional request per source.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c4a7d2e95b18"
down_revision: str | None = "8d1e6b0c5a92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE sources SET etag = NULL WHERE etag IS NOT NULL")


def downgrade() -> None:
    """Nothing to undo: the next sync saves a fresh ETag."""
