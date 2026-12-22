"""Shared fixtures: in-memory SQLite (tests only; production is MySQL 8), an app with the
DB dependency overridden, and helpers that sign a user in."""

import itertools
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  registers tables
from app.auth import create_session, hash_token
from app.config import get_settings
from app.db import Base, get_session
from app.main import create_app
from app.models import User, UserSession, new_id

pytest_plugins = ["tests.pipeline_fixtures"]


@pytest.fixture(autouse=True)
def no_claude_usage_db(monkeypatch):
    """Claude usage recording never reaches a real DB from tests (§11); tests that check it
    point `get_db_factory` at the test sessionmaker."""
    from app import claude_usage

    async def skip(*_args) -> None:
        return None

    monkeypatch.setattr(claude_usage, "_write", skip)


@pytest.fixture(autouse=True)
def key_encryption_key(monkeypatch):
    """Fresh Fernet master key per test (F-10); never a real secret."""
    from cryptography.fernet import Fernet

    from app import keys

    monkeypatch.setenv("OBOT_KEY_ENCRYPTION_KEY", Fernet.generate_key().decode())
    keys._fernet.cache_clear()
    yield
    keys._fernet.cache_clear()


@pytest.fixture
async def sessionmaker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def db(sessionmaker: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with sessionmaker() as session:
        yield session


@pytest.fixture
def app(sessionmaker: async_sessionmaker[AsyncSession]):
    application = create_app()

    async def _session() -> AsyncIterator[AsyncSession]:
        async with sessionmaker() as session:
            yield session

    application.dependency_overrides[get_session] = _session
    return application


@pytest.fixture
async def client(app) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@dataclass
class SignedIn:
    user: User
    client: httpx.AsyncClient


_github_ids = itertools.count(1000)


async def make_user(db: AsyncSession, *, login: str = "alice", role: str = "user") -> User:
    user = User(
        user_id=new_id("u_"),
        github_id=next(_github_ids),
        github_login=login,
        name=login,
        role=role,
    )
    db.add(user)
    await db.flush()
    return user


async def sign_in(db: AsyncSession, client: httpx.AsyncClient, user: User) -> SignedIn:
    """Give `client` a session cookie and the matching CSRF header for `user`."""
    token = await create_session(db, user)
    sess = await db.get(UserSession, hash_token(token))
    await db.commit()
    client.cookies.set(get_settings().session_cookie, token)
    client.headers["X-OBot-CSRF"] = sess.csrf_token
    return SignedIn(user=user, client=client)


@pytest.fixture
async def user_client(db: AsyncSession, client: httpx.AsyncClient) -> SignedIn:
    return await sign_in(db, client, await make_user(db))


@pytest.fixture
async def admin_client(db: AsyncSession, client: httpx.AsyncClient) -> SignedIn:
    return await sign_in(db, client, await make_user(db, login="root", role="admin"))


WEBHOOK_TEST_SECRET = "test_webhook_secret"  # noqa: S105  never a real secret


def post_signed_webhook(client: httpx.AsyncClient, payload: dict, event: str = "pull_request"):
    """POST a GitHub webhook signed with WEBHOOK_TEST_SECRET (set it with `webhook_secret_env`)."""
    import hashlib
    import hmac
    import json

    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(WEBHOOK_TEST_SECRET.encode(), body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": event, "Content-Type": "application/json"}
    return client.post(
        "/github/webhook", content=body, headers=headers | {"X-Hub-Signature-256": sig}
    )


@pytest.fixture
def webhook_secret_env(monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", WEBHOOK_TEST_SECRET)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
