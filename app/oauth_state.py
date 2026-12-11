"""OAuth state management shared by GitHub and DataGSM login flows (spec §4.2).

A random state token is stored hashed before the redirect, then consumed on the
callback. This prevents CSRF on the OAuth redirect and carries the post-login
destination URL and the linking user id (identity-link flow, AC5).
"""

import secrets
from datetime import timedelta

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import hash_token
from app.errors import ApiError
from app.models import OAuthState, utcnow

STATE_TTL = timedelta(minutes=10)


async def create_state(
    db: AsyncSession,
    provider: str,
    next_url: str | None = None,
    user_id: str | None = None,
) -> str:
    """Generate a random state, persist its hash, return the raw value."""
    raw = secrets.token_urlsafe(32)
    now = utcnow()
    db.add(
        OAuthState(
            state_hash=hash_token(raw),
            provider=provider,
            next_url=next_url,
            user_id=user_id,
            created_at=now,
            expires_at=now + STATE_TTL,
        )
    )
    await db.flush()
    return raw


async def consume_state(db: AsyncSession, raw_state: str, provider: str) -> OAuthState:
    """Verify and delete the state row; raise ApiError(400) on any failure."""
    row = await db.get(OAuthState, hash_token(raw_state))
    if row is None:
        raise ApiError(400, "VALIDATION_ERROR", "유효하지 않은 state 파라미터예요")
    if row.provider != provider:
        raise ApiError(400, "VALIDATION_ERROR", "유효하지 않은 state 파라미터예요")
    if row.expires_at <= utcnow():
        await db.execute(delete(OAuthState).where(OAuthState.state_hash == row.state_hash))
        raise ApiError(400, "VALIDATION_ERROR", "state가 만료됐어요. 다시 로그인해 주세요")
    await db.delete(row)
    await db.flush()
    return row
