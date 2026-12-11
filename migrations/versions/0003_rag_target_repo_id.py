"""rag target repo id (one rag per repo)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-11

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("rags") as batch:
        batch.add_column(sa.Column("target_repo_id", sa.BigInteger(), nullable=True))
        batch.create_unique_constraint("uq_rags_target_repo_id", ["target_repo_id"])


def downgrade() -> None:
    with op.batch_alter_table("rags") as batch:
        batch.drop_constraint("uq_rags_target_repo_id", type_="unique")
        batch.drop_column("target_repo_id")
