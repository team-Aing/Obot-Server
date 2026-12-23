"""ORM models for spec §5.1. MySQL rules (§3): utf8mb4 tables, JSON for structured fields,
utf8mb4_bin for case-sensitive slugs, no files in the DB (only a path + content hash)."""

import secrets
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

TABLE_ARGS = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_0900_ai_ci"}


def utcnow() -> datetime:
    """Naive UTC: MySQL DATETIME has no zone. Responses use `UtcDatetime` (app.schemas)."""
    return datetime.now(UTC).replace(tzinfo=None)


def new_id(prefix: str) -> str:
    return f"{prefix}{secrets.token_hex(6)}"


def ts() -> DateTime:
    """Microsecond timestamps on MySQL too (DATETIME defaults to whole seconds there)."""
    return DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql")


def bin_str(length: int) -> String:
    """Case-sensitive string: utf8mb4_bin on MySQL, plain elsewhere (tests run on SQLite)."""
    return String(length).with_variant(mysql.VARCHAR(length, collation="utf8mb4_bin"), "mysql")


class User(Base):
    __tablename__ = "users"
    __table_args__ = TABLE_ARGS

    user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    github_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    github_login: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(255))
    avatar_url: Mapped[str | None] = mapped_column(String(512))
    role: Mapped[str] = mapped_column(String(16), default="user")  # user | admin
    is_new: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(ts(), default=utcnow)
    # GitHub App user token — stored encrypted with the same Fernet as embed keys (§4.2)
    github_access_token_enc: Mapped[str | None] = mapped_column(Text)
    github_refresh_token_enc: Mapped[str | None] = mapped_column(Text)
    github_token_expires_at: Mapped[datetime | None] = mapped_column(ts())
    suspended_at: Mapped[datetime | None] = mapped_column(ts())
    suspended_reason: Mapped[str | None] = mapped_column(String(255))


class UserSettings(Base):
    """Defaults of the settings screen (F-18). No row until the user changes one."""

    __tablename__ = "user_settings"
    __table_args__ = TABLE_ARGS

    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    default_embedding: Mapped[str] = mapped_column(String(16))
    default_llm: Mapped[str] = mapped_column(String(16))
    pr_branch: Mapped[str] = mapped_column(String(255))
    theme: Mapped[str] = mapped_column(String(16))


class UserSession(Base):
    """Server-side session (§4.2). Only the SHA-256 of the cookie value is stored."""

    __tablename__ = "sessions"
    __table_args__ = TABLE_ARGS

    session_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id", ondelete="CASCADE"))
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(ts(), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(ts())


class Rag(Base):
    __tablename__ = "rags"
    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_rags_user_name"),
        UniqueConstraint("target_repo_id", name="uq_rags_target_repo_id"),
        TABLE_ARGS,
    )

    rag_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str | None] = mapped_column(String(100))  # set at wizard ② (F-05)
    status: Mapped[str] = mapped_column(String(20), default="draft")
    embedding_mode: Mapped[str] = mapped_column(String(8))  # obot | user
    embedding_provider: Mapped[str | None] = mapped_column(String(100))
    embedding_model: Mapped[str | None] = mapped_column(String(200))
    target: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # one RAG per repo (F-06): GitHub repo id of the saved target; unique, so the DB settles races
    target_repo_id: Mapped[int | None] = mapped_column(BigInteger)
    # slugs of shipped documents deleted since the last merge; the change PR removes their folders
    deleted_slugs: Mapped[list[str] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(ts(), default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(ts(), default=utcnow, onupdate=utcnow)


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("rag_id", "slug", name="uq_documents_rag_slug"), TABLE_ARGS)

    doc_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    rag_id: Mapped[str] = mapped_column(ForeignKey("rags.rag_id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    slug: Mapped[str] = mapped_column(bin_str(100))
    filename: Mapped[str] = mapped_column(String(255))
    format: Mapped[str] = mapped_column(String(8))  # json | jsonl | csv
    records: Mapped[int] = mapped_column(Integer, default=0)
    fields: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="processing")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    changed: Mapped[bool] = mapped_column(Boolean, default=False)
    # set when a PR job commits this document; deleting a shipped document removes its folder
    shipped: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    error: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    storage_path: Mapped[str | None] = mapped_column(String(512))
    content_hash: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(ts(), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(ts(), default=utcnow, onupdate=utcnow)


class Bot(Base):
    __tablename__ = "bots"
    __table_args__ = (UniqueConstraint("rag_id", "slug", name="uq_bots_rag_slug"), TABLE_ARGS)

    bot_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="CASCADE"), index=True
    )
    rag_id: Mapped[str] = mapped_column(ForeignKey("rags.rag_id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    slug: Mapped[str] = mapped_column(bin_str(100))
    doc_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    role: Mapped[str | None] = mapped_column(Text)
    tone: Mapped[str | None] = mapped_column(String(100))
    language: Mapped[str | None] = mapped_column(String(32))
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="draft")
    pr_number: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(ts(), default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(ts(), default=utcnow, onupdate=utcnow)


class PullRequest(Base):
    __tablename__ = "pull_requests"
    __table_args__ = TABLE_ARGS

    pr_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    rag_id: Mapped[str] = mapped_column(ForeignKey("rags.rag_id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(8))  # create | update | bot
    bot_id: Mapped[str | None] = mapped_column(ForeignKey("bots.bot_id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(16), default="creating")
    number: Mapped[int | None] = mapped_column(Integer)
    url: Mapped[str | None] = mapped_column(String(512))
    branch: Mapped[str] = mapped_column(bin_str(255))
    progress: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    files: Mapped[list[Any]] = mapped_column(JSON, default=list)
    # what this PR carries, so the merge webhook (§5.2) updates exactly these
    doc_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    bot_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    # data folders this PR deleted, so its merge clears exactly these from rags.deleted_slugs
    removed_slugs: Mapped[list[str] | None] = mapped_column(JSON)
    mergeable: Mapped[bool | None] = mapped_column(Boolean)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(ts(), default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(ts(), default=utcnow, onupdate=utcnow)


class ApiKey(Base):
    """Per-RAG OBot key of one kind, `embed` or `llm` (F-10). `key_hash` serves lookups;
    `key_encrypted` allows re-copy."""

    __tablename__ = "api_keys"
    __table_args__ = (
        UniqueConstraint("active_rag_id", "kind", name="uq_api_keys_active_rag_kind"),
        CheckConstraint(
            "(revoked_at IS NULL) = (active_rag_id IS NOT NULL)", name="ck_api_keys_active"
        ),
        TABLE_ARGS,
    )

    key_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    rag_id: Mapped[str] = mapped_column(ForeignKey("rags.rag_id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(8), default="embed", server_default="embed")
    env_name: Mapped[str] = mapped_column(String(32), default="OBOT_EMBED_KEY")
    prefix: Mapped[str] = mapped_column(String(32))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    key_encrypted: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(ts(), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(ts())
    last_used_at: Mapped[datetime | None] = mapped_column(ts())
    # = rag_id while active, NULL once revoked: the unique constraint allows one active key per
    # RAG and kind (§5.1). Set by app.keys; MySQL forbids a generated column over a CASCADE FK
    # column.
    active_rag_id: Mapped[str | None] = mapped_column(String(32))


class UsageRecord(Base):
    __tablename__ = "usage_records"
    __table_args__ = TABLE_ARGS

    key_id: Mapped[str] = mapped_column(
        ForeignKey("api_keys.key_id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    requests: Mapped[int] = mapped_column(BigInteger, default=0)
    tokens: Mapped[int] = mapped_column(BigInteger, default=0)


class ClaudeUsage(Base):
    """OBot's own Claude calls per day, model and purpose (F-16): token counts only."""

    __tablename__ = "claude_usage"
    __table_args__ = TABLE_ARGS

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    model: Mapped[str] = mapped_column(String(64), primary_key=True)
    purpose: Mapped[str] = mapped_column(String(16), primary_key=True)  # fill | prompt_draft
    requests: Mapped[int] = mapped_column(BigInteger, default=0)
    input_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    output_tokens: Mapped[int] = mapped_column(BigInteger, default=0)


class OAuthState(Base):
    """Short-lived server-side state for OAuth flows (§4.2). Deleted on consume."""

    __tablename__ = "oauth_states"
    __table_args__ = TABLE_ARGS

    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider: Mapped[str] = mapped_column(String(16))  # "github"
    next_url: Mapped[str | None] = mapped_column(String(512))
    # Populated when state was created by an already-signed-in user (identity-link flow, AC5)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.user_id", ondelete="CASCADE"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(ts(), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(ts(), index=True)


class GithubInstallation(Base):
    """Cached GitHub App installation per user (§4.2, F-06)."""

    __tablename__ = "github_installations"
    __table_args__ = TABLE_ARGS

    installation_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="CASCADE"), index=True
    )
    account: Mapped[str] = mapped_column(String(255))
    repo_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(ts(), default=utcnow)


class FailureLog(Base):
    """Failed uploads, embeddings and PR jobs (F-20). User-facing code and message only."""

    __tablename__ = "failure_logs"
    __table_args__ = TABLE_ARGS

    failure_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="CASCADE"), index=True
    )
    rag_id: Mapped[str | None] = mapped_column(
        ForeignKey("rags.rag_id", ondelete="SET NULL"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16))  # upload | embedding | pull_request
    target: Mapped[str] = mapped_column(String(255))
    code: Mapped[str] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(ts(), default=utcnow, index=True)


class AdminAction(Base):
    """Admin action log (F-20): outlives its target and its admin, so names are copied and the
    target has no foreign key."""

    __tablename__ = "admin_actions"
    __table_args__ = TABLE_ARGS

    action_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    admin_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.user_id", ondelete="SET NULL"), index=True
    )
    admin_login: Mapped[str] = mapped_column(String(255))
    # suspend | unsuspend | revoke_key | delete_bot | delete_rag
    action: Mapped[str] = mapped_column(String(32))
    target_type: Mapped[str] = mapped_column(String(16))  # user | key | bot | rag
    target_id: Mapped[str] = mapped_column(String(32))
    target_label: Mapped[str] = mapped_column(String(255))
    reason: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(ts(), default=utcnow, index=True)
