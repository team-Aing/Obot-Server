"""Async SQLAlchemy engine, session dependency, and declarative base (spec §3)."""

from collections.abc import AsyncIterator
from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import require_database_url


class Base(DeclarativeBase):
    pass


@lru_cache
def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    url = require_database_url()
    # READ COMMITTED: a plain read after taking a row lock sees rows committed meanwhile, and no
    # gap locks (which deadlock "check then insert" under REPEATABLE READ). Spec §3.
    opts = {"isolation_level": "READ COMMITTED"} if url.startswith("mysql") else {}
    engine = create_async_engine(url, pool_pre_ping=True, **opts)
    return async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session
