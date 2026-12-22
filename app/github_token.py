"""The user's GitHub token: stored encrypted with its refresh token, renewed before it expires
(spec §4.2). Renewal keeps a signed-in user connected past GitHub's 8-hour token lifetime."""

import logging
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.auth import lock_user
from app.errors import ApiError
from app.github_client import refresh_user_token
from app.models import User, utcnow

log = logging.getLogger(__name__)

_MARGIN = timedelta(minutes=5)  # renew early so the token outlives the request that uses it


def store(user: User, token: dict) -> None:
    """Save GitHub's token response. No `expires_in` / `refresh_token`: the token never expires."""
    refresh, expires_in = token.get("refresh_token"), token.get("expires_in")
    user.github_access_token_enc = keys.encrypt_value(token["access_token"])
    user.github_refresh_token_enc = keys.encrypt_value(refresh) if refresh else None
    user.github_token_expires_at = (
        utcnow() + timedelta(seconds=int(expires_in)) if expires_in else None
    )


def _due(user: User) -> bool:
    expires = user.github_token_expires_at
    return bool(user.github_refresh_token_enc and expires and expires <= utcnow() + _MARGIN)


async def ensure_fresh(db: AsyncSession, user: User) -> None:
    """Renew the stored token when it is about to expire. Best effort, never raises for GitHub: the
    old token stays, and once expired its 401 makes the client ask for a new login (F-06)."""
    if not _due(user):
        return
    # A refresh token works once: concurrent requests wait here, then see the renewed one
    await lock_user(db, user)
    try:
        if _due(user):
            token = await refresh_user_token(keys.decrypt_value(user.github_refresh_token_enc))
            if token is None:
                user.github_refresh_token_enc = None  # dead: do not retry it on every request
            else:
                store(user, token)
    except ApiError as e:  # this runs before endpoints' own checks: must not turn them into 502
        log.warning("GitHub token renewal failed: %s", e.code)
    finally:
        await db.commit()  # release the row lock
