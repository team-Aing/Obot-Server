"""admin logs: rebuild failure_logs and admin_actions with the F-20 columns

Drops both tables of 0011: no released code ever wrote to them. No other table is touched.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-23

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision: str = "0012"
down_revision: str | Sequence[str] | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # if_exists: MySQL commits each DDL statement, so an interrupted run must be repeatable
    op.drop_table("admin_actions", if_exists=True)
    op.drop_table("failure_logs", if_exists=True)
    timestamp = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql")
    op.create_table(
        "failure_logs",
        sa.Column("failure_id", sa.String(32), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(32),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "rag_id",
            sa.String(32),
            sa.ForeignKey("rags.rag_id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("target", sa.String(255), nullable=False),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("created_at", timestamp, nullable=False),
        sa.Index("ix_failure_logs_user_id", "user_id"),
        sa.Index("ix_failure_logs_rag_id", "rag_id"),
        sa.Index("ix_failure_logs_created_at", "created_at"),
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
        sa.Column("admin_login", sa.String(255), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("target_type", sa.String(16), nullable=False),
        sa.Column("target_id", sa.String(32), nullable=False),
        sa.Column("target_label", sa.String(255), nullable=False),
        sa.Column("reason", sa.String(255), nullable=True),
        sa.Column("created_at", timestamp, nullable=False),
        sa.Index("ix_admin_actions_admin_id", "admin_id"),
        sa.Index("ix_admin_actions_created_at", "created_at"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )


def downgrade() -> None:
    op.drop_table("admin_actions")
    op.drop_table("failure_logs")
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
