"""Server settings, read from the environment (server `.env`, spec F-17)."""

import os
from dataclasses import dataclass, field
from functools import lru_cache


def _csv(name: str) -> frozenset[str]:
    return frozenset(v.strip().lower() for v in os.environ.get(name, "").split(",") if v.strip())


@dataclass(frozen=True)
class Settings:
    database_url: str = field(
        default_factory=lambda: os.environ.get(
            "DATABASE_URL", "mysql+asyncmy://obot:obot@127.0.0.1:3306/obot?charset=utf8mb4"
        )
    )
    # §4.1: GitHub logins granted the admin role on login
    admin_github_logins: frozenset[str] = field(default_factory=lambda: _csv("ADMIN_GITHUB_LOGINS"))
    session_cookie: str = "obot_session"


@lru_cache
def get_settings() -> Settings:
    return Settings()
