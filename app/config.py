"""Server settings, read from the environment (server `.env`, spec F-17)."""

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _env(name: str, default: str) -> str:
    """An empty value (`KEY=` left in .env) means "use the default", like a missing key."""
    return os.environ.get(name) or default


def _csv(name: str) -> frozenset[str]:
    return frozenset(v.strip().lower() for v in os.environ.get(name, "").split(",") if v.strip())


@dataclass(frozen=True)
class Settings:
    # e.g. mysql+asyncmy://user:pass@host:3306/obot?charset=utf8mb4 — no default on purpose
    database_url: str = field(default_factory=lambda: os.environ.get("DATABASE_URL", ""))
    # §4.1: GitHub logins granted the admin role on login
    admin_github_logins: frozenset[str] = field(default_factory=lambda: _csv("ADMIN_GITHUB_LOGINS"))
    session_cookie: str = "obot_session"
    # GitHub App — all optional: missing means the feature is unavailable, not a startup error
    github_app_id: str = field(default_factory=lambda: os.environ.get("GITHUB_APP_ID", ""))
    github_private_key: str = field(
        default_factory=lambda: os.environ.get("GITHUB_PRIVATE_KEY", "")
    )
    github_client_id: str = field(default_factory=lambda: os.environ.get("GITHUB_CLIENT_ID", ""))
    github_client_secret: str = field(
        default_factory=lambda: os.environ.get("GITHUB_CLIENT_SECRET", "")
    )
    github_webhook_secret: str = field(
        default_factory=lambda: os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    )
    github_app_name: str = field(default_factory=lambda: _env("GITHUB_APP_NAME", "obot"))
    # DataGSM OAuth — §4.2
    datagsm_client_id: str = field(default_factory=lambda: os.environ.get("DATAGSM_CLIENT_ID", ""))
    datagsm_client_secret: str = field(
        default_factory=lambda: os.environ.get("DATAGSM_CLIENT_SECRET", "")
    )
    datagsm_auth_url: str = field(default_factory=lambda: os.environ.get("DATAGSM_AUTH_URL", ""))
    datagsm_token_url: str = field(default_factory=lambda: os.environ.get("DATAGSM_TOKEN_URL", ""))
    datagsm_userinfo_url: str = field(
        default_factory=lambda: os.environ.get("DATAGSM_USERINFO_URL", "")
    )
    # Uploaded files and parsed records live on disk, never in MySQL (§3)
    storage_dir: Path = field(default_factory=lambda: Path(_env("STORAGE_DIR", "storage")))
    max_upload_mb: int = field(default_factory=lambda: int(_env("MAX_UPLOAD_MB", "50")))
    # all of one user's documents together (source files), decided 2026-12-12
    max_user_upload_mb: int = field(default_factory=lambda: int(_env("MAX_USER_UPLOAD_MB", "100")))
    # PR pipeline (F-17): OBot's own Claude key for slot fill, the internal embedding server, and
    # the public base URL written into generated config.json as obot_base_url
    anthropic_api_key: str = field(default_factory=lambda: os.environ.get("ANTHROPIC_API_KEY", ""))
    obot_fill_model: str = field(
        default_factory=lambda: _env("OBOT_FILL_MODEL", "claude-sonnet-5-5")
    )
    # shown next to the month's estimated Claude cost on the admin page; empty = no budget (F-16)
    claude_monthly_budget_usd: float | None = field(
        default_factory=lambda: (
            float(v) if (v := os.environ.get("OBOT_CLAUDE_MONTHLY_BUDGET_USD")) else None
        )
    )
    obot_embed_server_url: str = field(
        default_factory=lambda: os.environ.get("OBOT_EMBED_SERVER_URL", "").rstrip("/")
    )
    obot_embed_server_key: str = field(
        default_factory=lambda: os.environ.get("OBOT_EMBED_SERVER_KEY", "")
    )
    # per-key limits of the public embedding API (F-15); 0 = off until values are set
    obot_embed_rpm: int = field(default_factory=lambda: int(os.environ.get("OBOT_EMBED_RPM") or 0))
    obot_embed_tokens_per_day: int = field(
        default_factory=lambda: int(os.environ.get("OBOT_EMBED_TOKENS_PER_DAY") or 0)
    )
    # OBot LLM API (F-15a): the internal chat server and its limits; 0 = off until values are set
    obot_llm_server_url: str = field(
        default_factory=lambda: os.environ.get("OBOT_LLM_SERVER_URL", "").rstrip("/")
    )
    obot_llm_server_key: str = field(
        default_factory=lambda: os.environ.get("OBOT_LLM_SERVER_KEY", "")
    )
    obot_llm_rpm: int = field(default_factory=lambda: int(os.environ.get("OBOT_LLM_RPM") or 0))
    obot_llm_tokens_per_day: int = field(
        default_factory=lambda: int(os.environ.get("OBOT_LLM_TOKENS_PER_DAY") or 0)
    )
    obot_public_url: str = field(
        default_factory=lambda: os.environ.get("OBOT_PUBLIC_URL", "").rstrip("/")
    )
    # chat URL of the OBot guide chatbot (F-19), on this server's loopback; empty = no guide
    obot_guide_url: str = field(default_factory=lambda: os.environ.get("OBOT_GUIDE_URL", ""))
    # Frontend base URL for same-site cookie deployment (§4.2)
    frontend_base_url: str = field(
        default_factory=lambda: _env("FRONTEND_BASE_URL", "http://localhost:3000")
    )
    # Set OBOT_DOCS=1 to expose /docs and /redoc in production (default: off)
    docs_enabled: bool = field(default_factory=lambda: os.environ.get("OBOT_DOCS", "") == "1")


def require_database_url() -> str:
    url = get_settings().database_url
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    return url


@lru_cache
def get_settings() -> Settings:
    return Settings()
