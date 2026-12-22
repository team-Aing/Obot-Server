"""user settings: per-user defaults of the settings screen (F-18)

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-22

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_settings",
        sa.Column(
            "user_id",
            sa.String(length=32),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("default_embedding", sa.String(length=16), nullable=False),
        sa.Column("default_llm", sa.String(length=16), nullable=False),
        sa.Column("pr_branch", sa.String(length=255), nullable=False),
        sa.Column("theme", sa.String(length=16), nullable=False),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )


def downgrade() -> None:
    op.drop_table("user_settings")
