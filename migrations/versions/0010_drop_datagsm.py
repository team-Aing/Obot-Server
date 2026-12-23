"""remove DataGSM identity column from users

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-23

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        # MySQL requires explicit constraint drops before column drop.
        # The unique index on datagsm_id was created with the column name as index name.
        op.execute("ALTER TABLE users DROP CHECK ck_users_identity")
        op.execute("ALTER TABLE users DROP INDEX datagsm_id")
        op.execute("ALTER TABLE users DROP COLUMN datagsm_id")
    else:
        # SQLite batch mode: drop named check constraint first, then drop the column.
        # The unnamed unique constraint disappears automatically when the table is rebuilt.
        with op.batch_alter_table("users") as batch_op:
            batch_op.drop_constraint("ck_users_identity", type_="check")
            batch_op.drop_column("datagsm_id")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        op.execute("ALTER TABLE users ADD COLUMN datagsm_id VARCHAR(64) DEFAULT NULL")
        op.execute("ALTER TABLE users ADD UNIQUE INDEX datagsm_id (datagsm_id)")
        op.execute(
            "ALTER TABLE users ADD CONSTRAINT ck_users_identity "
            "CHECK (github_id IS NOT NULL OR datagsm_id IS NOT NULL)"
        )
    else:
        with op.batch_alter_table("users") as batch_op:
            batch_op.add_column(sa.Column("datagsm_id", sa.String(length=64), nullable=True))
            batch_op.create_unique_constraint("uq_users_datagsm_id", ["datagsm_id"])
            batch_op.create_check_constraint(
                "ck_users_identity",
                "github_id IS NOT NULL OR datagsm_id IS NOT NULL",
            )
