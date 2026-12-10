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
    # batch: SQLite can only add constraints by recreating the table
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(sa.Column("active_rag_id", sa.String(length=32), nullable=True))
    op.execute("UPDATE api_keys SET active_rag_id = rag_id WHERE revoked_at IS NULL")
    with op.batch_alter_table("api_keys") as batch:
        batch.create_unique_constraint("uq_api_keys_active_rag_id", ["active_rag_id"])
        batch.create_check_constraint(
            "ck_api_keys_active", "(revoked_at IS NULL) = (active_rag_id IS NOT NULL)"
        )


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_constraint("ck_api_keys_active", type_="check")
        batch.drop_constraint("uq_api_keys_active_rag_id", type_="unique")
        batch.drop_column("active_rag_id")
