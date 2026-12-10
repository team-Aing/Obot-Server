"""one active embed key per rag

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-11

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # batch: SQLite cannot ALTER TABLE ADD a STORED generated column, so it recreates the table
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(
            sa.Column(
                "active_rag_id",
                sa.String(length=32),
                sa.Computed("CASE WHEN revoked_at IS NULL THEN rag_id END", persisted=True),
                nullable=True,
            )
        )
        batch.create_unique_constraint("uq_api_keys_active_rag_id", ["active_rag_id"])


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_constraint("uq_api_keys_active_rag_id", type_="unique")
        batch.drop_column("active_rag_id")
