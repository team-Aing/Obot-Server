"""auth github tokens and installations

Adds GitHub App user token storage to users, the oauth_states table for OAuth
state management, and the github_installations table for installation caching.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-11

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("github_access_token_enc", sa.Text(), nullable=True))
        batch.add_column(sa.Column("github_refresh_token_enc", sa.Text(), nullable=True))
        batch.add_column(
            sa.Column(
                "github_token_expires_at",
                sa.DateTime().with_variant(
                    sa.dialects.mysql.DATETIME(fsp=6),
                    "mysql",  # type: ignore[attr-defined]
                ),
                nullable=True,
            )
        )

    op.create_table(
        "oauth_states",
        sa.Column("state_hash", sa.String(64), primary_key=True),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("next_url", sa.String(512), nullable=True),
        sa.Column(
            "user_id",
            sa.String(32),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=True,
            index=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime().with_variant(sa.dialects.mysql.DATETIME(fsp=6), "mysql"),  # type: ignore[attr-defined]
            nullable=False,
        ),
        sa.Column(
            "expires_at",
            sa.DateTime().with_variant(sa.dialects.mysql.DATETIME(fsp=6), "mysql"),  # type: ignore[attr-defined]
            nullable=False,
            index=True,
        ),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )

    op.create_table(
        "github_installations",
        sa.Column("installation_id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "user_id",
            sa.String(32),
            sa.ForeignKey("users.user_id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("account", sa.String(255), nullable=False),
        sa.Column("repo_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "updated_at",
            sa.DateTime().with_variant(sa.dialects.mysql.DATETIME(fsp=6), "mysql"),  # type: ignore[attr-defined]
            nullable=False,
        ),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )


def downgrade() -> None:
    op.drop_table("github_installations")
    op.drop_table("oauth_states")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("github_token_expires_at")
        batch.drop_column("github_refresh_token_enc")
        batch.drop_column("github_access_token_enc")
