"""Races SQLite cannot show (it ignores FOR UPDATE). Runs only when OBOT_TEST_MYSQL_URL points at a
migrated MySQL 8 (CI sets it after `alembic upgrade head`)."""

import asyncio
import os
import secrets
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.db import get_session, make_engine
from app.documents import service
from app.main import create_app
from app.models import ApiKey, Document, FailureLog, Rag, UsageRecord, User, new_id
from app.routers.metered import record_usage
from tests.conftest import make_user, sign_in

MYSQL_URL = os.environ.get("OBOT_TEST_MYSQL_URL", "")
pytestmark = pytest.mark.skipif(not MYSQL_URL, reason="needs OBOT_TEST_MYSQL_URL (CI MySQL)")


@pytest.fixture
async def mysql_maker() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(MYSQL_URL)  # the production engine settings, incl. READ COMMITTED
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def mysql_client(mysql_maker) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app()

    async def _session() -> AsyncIterator[AsyncSession]:
        async with mysql_maker() as s:
            yield s

    app.dependency_overrides[get_session] = _session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        async with mysql_maker() as db:
            user = await make_user(db, login=f"race-{secrets.token_hex(4)}")
            user.github_id = secrets.randbelow(10**12)  # re-runnable on the same database
            await sign_in(db, c, user)
        yield c


async def _active(mysql_maker, rag_id: str) -> int:
    async with mysql_maker() as db:
        q = select(ApiKey).where(ApiKey.rag_id == rag_id, ApiKey.revoked_at.is_(None))
        return len((await db.execute(q)).scalars().all())


async def test_concurrent_mode_changes_keep_exactly_one_active_key(mysql_client, mysql_maker):
    c = mysql_client
    rag_id = (
        await c.post("/rags", json={"embedding_mode": "user", "provider": "p", "model": "m"})
    ).json()["rag_id"]

    # double-click: two user → obot switches at once must issue one key, not two
    results = await asyncio.gather(
        *(c.put(f"/rags/{rag_id}/embedding", json={"embedding_mode": "obot"}) for _ in range(5))
    )
    assert [r.status_code for r in results] == [200] * 5
    assert await _active(mysql_maker, rag_id) == 1

    # mixed switches: the final mode and the key state must agree
    bodies = [
        {"embedding_mode": "user", "provider": "p", "model": "m"},
        {"embedding_mode": "obot"},
    ] * 3
    results = await asyncio.gather(*(c.put(f"/rags/{rag_id}/embedding", json=b) for b in bodies))
    assert {r.status_code for r in results} == {200}
    async with mysql_maker() as db:
        mode = (await db.get(Rag, rag_id)).embedding_mode
    assert await _active(mysql_maker, rag_id) == (1 if mode == "obot" else 0)


async def test_concurrent_creates_do_not_deadlock(mysql_client):
    results = await asyncio.gather(
        *(mysql_client.post("/rags", json={"embedding_mode": "obot"}) for _ in range(8))
    )
    assert [r.status_code for r in results] == [201] * 8


async def test_failure_log_never_fails_a_parallel_upload(
    mysql_client, mysql_maker, tmp_path, monkeypatch
):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    get_settings.cache_clear()
    app = mysql_client._transport.app
    app.dependency_overrides[service.get_db_factory] = lambda: mysql_maker
    rag_id = (await mysql_client.post("/rags", json={"embedding_mode": "obot"})).json()["rag_id"]
    good, bad = ("a.csv", b"sku,price\nP1,100\n"), ("b.pdf", b"x")

    # every request locks the RAG, then the user; the log's foreign keys need both rows too
    results = await asyncio.gather(
        *(
            mysql_client.post(f"/rags/{rag_id}/documents", files=[("files", f) for f in files])
            for files in [[good], [bad], [good, bad]] * 5
        )
    )
    get_settings.cache_clear()
    assert [r.status_code for r in results] == [200] * 15
    async with mysql_maker() as db:
        q = select(func.count()).select_from(FailureLog).where(FailureLog.rag_id == rag_id)
        assert await db.scalar(q) == 10


async def test_parallel_usage_on_one_key_never_deadlocks(mysql_client, mysql_maker):
    rag_id = (await mysql_client.post("/rags", json={"embedding_mode": "obot"})).json()["rag_id"]
    by_rag = select(ApiKey).where(ApiKey.rag_id == rag_id)

    async def call(tokens: int) -> None:
        async with mysql_maker() as db:
            await record_usage(db, (await db.execute(by_rag)).scalar_one(), tokens)

    results = await asyncio.gather(*(call(n) for n in range(1, 151)), return_exceptions=True)
    failed = [r for r in results if r is not None]
    assert not failed, f"{len(failed)} of 150 failed, first: {failed[0]!r}"
    async with mysql_maker() as db:
        key = (await db.execute(by_rag)).scalar_one()
        q = select(func.sum(UsageRecord.requests), func.sum(UsageRecord.tokens)).where(
            UsageRecord.key_id == key.key_id
        )
        assert tuple((await db.execute(q)).one()) == (150, sum(range(1, 151)))
        assert key.last_used_at is not None


async def test_bot_creation_locks_the_rag_before_the_user(mysql_client, mysql_maker):
    c = mysql_client
    rag_id = (await c.post("/rags", json={"embedding_mode": "obot"})).json()["rag_id"]
    async with mysql_maker() as db:
        rag = await db.get(Rag, rag_id)
        doc = Document(doc_id=new_id("doc_"), rag_id=rag_id, name="a", slug="a", filename="a.csv")
        doc.format, doc.status = "csv", "ok"
        db.add(doc)
        await db.commit()
        # an upload in progress: it holds the RAG and asks for the user next
        await db.refresh(rag, with_for_update=True)
        bot = {"rag_id": rag_id, "name": "b", "slug": "b", "doc_ids": [doc.doc_id]}
        request = asyncio.create_task(c.post("/bots", json=bot))
        await asyncio.sleep(0.5)
        assert not request.done()  # waits for the RAG, and must not hold the user meanwhile
        await db.get(User, rag.user_id, with_for_update=True)
        await db.commit()
    assert (await request).status_code == 201
