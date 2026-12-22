"""document lifecycle: shipped flag, deleted slugs on rags, removed slugs on pull requests

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-12

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("rags") as batch:
        batch.add_column(sa.Column("deleted_slugs", sa.JSON(), nullable=True))
    with op.batch_alter_table("documents") as batch:
        batch.add_column(
            sa.Column("shipped", sa.Boolean(), nullable=False, server_default=sa.false())
        )
    with op.batch_alter_table("pull_requests") as batch:
        batch.add_column(sa.Column("removed_slugs", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pull_requests") as batch:
        batch.drop_column("removed_slugs")
    with op.batch_alter_table("documents") as batch:
        batch.drop_column("shipped")
    with op.batch_alter_table("rags") as batch:
        batch.drop_column("deleted_slugs")
