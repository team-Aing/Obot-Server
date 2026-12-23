"""admin moderation: user suspension, failure logs, admin action audit trail

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-23

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | Sequence[str] | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        op.execute("ALTER TABLE users ADD COLUMN suspended_at DATETIME(6) DEFAULT NULL")
        op.execute("ALTER TABLE users ADD COLUMN suspended_reason VARCHAR(255) DEFAULT NULL")
        op.execute("ALTER TABLE api_keys ADD COLUMN last_used_at DATETIME(6) DEFAULT NULL")
    else:
        with op.batch_alter_table("users") as b:
            b.add_column(sa.Column("suspended_at", sa.DateTime(), nullable=True))
            b.add_column(sa.Column("suspended_reason", sa.String(255), nullable=True))
        with op.batch_alter_table("api_keys") as b:
            b.add_column(sa.Column("last_used_at", sa.DateTime(), nullable=True))

    op.create_table(
        "failure_logs",
        sa.Column("log_id", sa.String(32), primary_key=True),
        sa.Column(
            "key_id",
            sa.String(32),
            sa.ForeignKey("api_keys.key_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.Column("message", sa.String(500), nullable=False),
        sa.Index("ix_failure_logs_key_id", "key_id"),
        sa.Index("ix_failure_logs_occurred_at", "occurred_at"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    op.create_table(
        "admin_actions",
        sa.Column("action_id", sa.String(32), primary_key=True),
        sa.Column(
            "admin_id",
            sa.String(32),
            sa.ForeignKey("users.user_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column(
            "target_user_id",
            sa.String(32),
            sa.ForeignKey("users.user_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.Index("ix_admin_actions_occurred_at", "occurred_at"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )


def downgrade() -> None:
    op.drop_table("admin_actions")
    op.drop_table("failure_logs")
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        op.execute("ALTER TABLE api_keys DROP COLUMN last_used_at")
        op.execute("ALTER TABLE users DROP COLUMN suspended_reason")
        op.execute("ALTER TABLE users DROP COLUMN suspended_at")
    else:
        with op.batch_alter_table("api_keys") as b:
            b.drop_column("last_used_at")
        with op.batch_alter_table("users") as b:
            b.drop_column("suspended_reason")
            b.drop_column("suspended_at")
