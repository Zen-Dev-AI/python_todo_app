"""expire idempotency keys

Revision ID: 8d1e6b0c5a92
Revises: 3f9c2a1d7b4e
Create Date: 2026-12-21 17:05:00+00:00

Keys used to live forever: the table grew without bound and a key could never
be reused. Now each key expires 24 hours after it was first used.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8d1e6b0c5a92"
down_revision: str | None = "3f9c2a1d7b4e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Add with a default so existing rows get a value, then drop the default:
    # the application always sets it. (Since Postgres 11, adding a column with
    # a non-volatile default doesn't rewrite the table; now() is stable.)
    op.add_column(
        "idempotency_keys",
        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now() + interval '24 hours'"),
            nullable=False,
        ),
    )
    op.alter_column("idempotency_keys", "expires_at", server_default=None)
    # A small table, so a plain index build is fine here.
    op.create_index(
        "ix_idempotency_keys_expires_at", "idempotency_keys", ["expires_at"]
    )
    op.drop_index("ix_idempotency_keys_created_at", table_name="idempotency_keys")


def downgrade() -> None:
    op.create_index(
        "ix_idempotency_keys_created_at", "idempotency_keys", ["created_at"]
    )
    op.drop_index("ix_idempotency_keys_expires_at", table_name="idempotency_keys")
    op.drop_column("idempotency_keys", "expires_at")
