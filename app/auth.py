"""Session auth dependencies (spec §4.2, §4.3). The login flows that create sessions are F-02."""

import hashlib
import secrets
from datetime import datetime, timedelta

from fastapi import Depends, Request
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.errors import ApiError
from app.models import Bot, Rag, User, UserSession, utcnow

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SESSION_TTL = timedelta(days=14)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def create_session(db: AsyncSession, user: User, now: datetime | None = None) -> str:
    """Create a session for `user`; returns the raw cookie value (only its hash is stored)."""
    now = now or utcnow()
    token = secrets.token_urlsafe(32)
    db.add(
        UserSession(
            session_hash=hash_token(token),
            user_id=user.user_id,
            csrf_token=secrets.token_urlsafe(32),
            created_at=now,
            expires_at=now + SESSION_TTL,
        )
    )
    await db.flush()
    return token


async def current_session(request: Request, db: AsyncSession = Depends(get_session)) -> UserSession:
    token = request.cookies.get(get_settings().session_cookie)
    sess = await db.get(UserSession, hash_token(token)) if token else None
    if sess is None or sess.expires_at <= utcnow():
        raise ApiError(401, "UNAUTHORIZED", "로그인이 필요해요")
    return sess


async def require_csrf(request: Request, sess: UserSession = Depends(current_session)) -> None:
    """Double-submit check for state-changing requests (§4.2)."""
    if request.method in SAFE_METHODS:
        return
    header = request.headers.get("X-OBot-CSRF", "")
    if not secrets.compare_digest(header.encode(), sess.csrf_token.encode()):
        raise ApiError(403, "FORBIDDEN", "CSRF 토큰이 맞지 않아요")


async def current_user(
    sess: UserSession = Depends(current_session), db: AsyncSession = Depends(get_session)
) -> User:
    user = await db.get(User, sess.user_id)
    if user is None:
        raise ApiError(401, "UNAUTHORIZED", "로그인이 필요해요")
    if user.suspended_at is not None:
        raise ApiError(403, "ACCOUNT_SUSPENDED", user.suspended_reason)
    return user


async def lock_user(db: AsyncSession, user: User) -> None:
    """Take the user row lock. Lock RAG rows first when both are needed."""
    try:
        await db.refresh(user, with_for_update=True)
    except InvalidRequestError:  # the account was deleted since the caller loaded it
        raise ApiError(401, "UNAUTHORIZED", "로그인이 필요해요") from None


async def require_admin(user: User = Depends(current_user)) -> User:
    if user.role != "admin":
        raise ApiError(403, "FORBIDDEN", "관리자만 볼 수 있어요")
    return user


async def optional_session(
    request: Request, db: AsyncSession = Depends(get_session)
) -> UserSession | None:
    """Session if the cookie is valid; None otherwise (no error raised)."""
    token = request.cookies.get(get_settings().session_cookie)
    if not token:
        return None
    sess = await db.get(UserSession, hash_token(token))
    if sess is None or sess.expires_at <= utcnow():
        return None
    return sess


async def optional_user(
    sess: UserSession | None = Depends(optional_session),
    db: AsyncSession = Depends(get_session),
) -> User | None:
    if sess is None:
        return None
    return await db.get(User, sess.user_id)


async def get_owned_rag(db: AsyncSession, rag_id: str, user: User) -> Rag:
    """§4.3: another user's RAG is indistinguishable from a missing one (404)."""
    rag = await db.get(Rag, rag_id)
    if rag is None or rag.user_id != user.user_id:
        raise ApiError(404, "NOT_FOUND", "RAG를 찾을 수 없어요")
    return rag


async def get_owned_bot(db: AsyncSession, bot_id: str, user: User) -> Bot:
    bot = await db.get(Bot, bot_id)
    if bot is None or bot.user_id != user.user_id:
        raise ApiError(404, "NOT_FOUND", "봇을 찾을 수 없어요")
    return bot
