"""api key kind: embed or llm, one active key per rag and kind

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-15

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # batch: SQLite can only change constraints by recreating the table
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(
            sa.Column("kind", sa.String(length=8), nullable=False, server_default="embed")
        )
        batch.drop_constraint("uq_api_keys_active_rag_id", type_="unique")
        batch.create_unique_constraint("uq_api_keys_active_rag_kind", ["active_rag_id", "kind"])


def downgrade() -> None:
    op.execute("DELETE FROM api_keys WHERE kind = 'llm'")  # the old schema holds embed keys only
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_constraint("uq_api_keys_active_rag_kind", type_="unique")
        batch.create_unique_constraint("uq_api_keys_active_rag_id", ["active_rag_id"])
        batch.drop_column("kind")
