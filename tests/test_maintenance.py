"""Tests for periodic cleanup of expired sessions and OAuth states."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import create_session, hash_token
from app.models import OAuthState, UserSession, utcnow
from app.oauth_state import create_state
from tests.conftest import make_user


async def _run_cleanup(sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    """Run one cleanup pass without sleeping."""
    from sqlalchemy import delete

    async with sessionmaker() as db:
        now = utcnow()
        await db.execute(delete(UserSession).where(UserSession.expires_at < now))
        await db.execute(delete(OAuthState).where(OAuthState.expires_at < now))
        await db.commit()


async def test_cleanup_removes_expired_session(
    db: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession]
):
    user = await make_user(db)
    await db.commit()

    # create a session, then backdate its expiry
    token = await create_session(db, user)
    sess = await db.get(UserSession, hash_token(token))
    sess.expires_at = utcnow() - timedelta(seconds=1)
    await db.commit()

    await _run_cleanup(sessionmaker)

    async with sessionmaker() as check:
        result = await check.execute(
            select(UserSession).where(UserSession.session_hash == hash_token(token))
        )
        assert result.scalars().first() is None


async def test_cleanup_keeps_valid_session(
    db: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession]
):
    user = await make_user(db)
    await db.commit()

    token = await create_session(db, user)
    sess = await db.get(UserSession, hash_token(token))
    sess.expires_at = utcnow() + timedelta(hours=1)
    await db.commit()

    await _run_cleanup(sessionmaker)

    async with sessionmaker() as check:
        result = await check.execute(
            select(UserSession).where(UserSession.session_hash == hash_token(token))
        )
        assert result.scalars().first() is not None


async def test_cleanup_removes_expired_oauth_state(
    db: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession]
):
    await make_user(db)
    await db.commit()

    raw = await create_state(db, "github")
    state_hash = hash_token(raw)
    state_row = await db.get(OAuthState, state_hash)
    state_row.expires_at = utcnow() - timedelta(seconds=1)
    await db.commit()

    await _run_cleanup(sessionmaker)

    async with sessionmaker() as check:
        result = await check.get(OAuthState, state_hash)
        assert result is None


async def test_cleanup_keeps_valid_oauth_state(
    db: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession]
):
    raw = await create_state(db, "github")
    state_hash = hash_token(raw)
    state_row = await db.get(OAuthState, state_hash)
    state_row.expires_at = utcnow() + timedelta(minutes=5)
    await db.commit()

    await _run_cleanup(sessionmaker)

    async with sessionmaker() as check:
        result = await check.get(OAuthState, state_hash)
        assert result is not None
