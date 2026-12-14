"""Async SQLAlchemy engine, session dependency, and declarative base (spec §3)."""

from collections.abc import AsyncIterator
from functools import lru_cache

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.config import require_database_url


class Base(DeclarativeBase):
    pass


def make_engine(url: str) -> AsyncEngine:
    # READ COMMITTED: a plain read after taking a row lock sees rows committed meanwhile, and no
    # gap locks (which deadlock "check then insert" under REPEATABLE READ). Spec §3.
    opts = {"isolation_level": "READ COMMITTED"} if url.startswith("mysql") else {}
    # recycle: drop connections before MySQL's wait_timeout or a proxy silently closes them
    return create_async_engine(url, pool_pre_ping=True, pool_recycle=1800, **opts)


@lru_cache
def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(make_engine(require_database_url()), expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session
