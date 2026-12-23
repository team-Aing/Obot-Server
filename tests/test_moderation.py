"""Tests for app/moderation.py and the hooks it adds to current_user and verify_key."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TCH002

from app import keys, moderation
from app.models import ApiKey, FailureLog, Rag, new_id, utcnow
from tests.conftest import make_user, sign_in

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _admin(db: AsyncSession):
    return await make_user(db, login="root", role="admin")


async def _rag(db: AsyncSession, user_id: str) -> Rag:
    rag = Rag(
        rag_id=new_id("rag_"),
        user_id=user_id,
        name="test",
        status="draft",
        embedding_mode="obot",
    )
    db.add(rag)
    await db.commit()
    return rag


# ---------------------------------------------------------------------------
# current_user: suspended user → 403
# ---------------------------------------------------------------------------


async def test_suspended_user_is_403(db, client):
    user = await make_user(db)
    signed = await sign_in(db, client, user)
    # active user gets 200
    assert (await signed.client.get("/users/me")).status_code == 200

    await moderation.suspend_user(db, await _admin(db), user.user_id, "policy violation")

    assert (await signed.client.get("/users/me")).status_code == 403


async def test_unsuspended_user_works(db, client):
    user = await make_user(db)
    signed = await sign_in(db, client, user)

    await moderation.suspend_user(db, await _admin(db), user.user_id, "test")
    assert (await signed.client.get("/users/me")).status_code == 403

    await moderation.unsuspend_user(db, await _admin(db), user.user_id)
    assert (await signed.client.get("/users/me")).status_code == 200


async def test_active_user_not_affected(db, user_client):
    """Non-suspended users are not affected — no regression."""
    assert (await user_client.client.get("/users/me")).status_code == 200


# ---------------------------------------------------------------------------
# verify_key: suspended owner → None → 401
# ---------------------------------------------------------------------------


async def test_suspended_key_owner_returns_401(db, app):
    """key_auth raises 401 when the key's RAG owner is suspended."""
    from fastapi import Depends

    from app.routers.metered import key_auth

    embed_dep = key_auth("embed", "인증이 필요해요")

    # Register a minimal probe endpoint using the embed key_auth dependency
    @app.get("/test-embed-auth")
    async def probe(key: ApiKey = Depends(embed_dep)) -> dict:
        return {"key_id": key.key_id}

    user = await make_user(db)
    rag = await _rag(db, user.user_id)
    _, raw = await keys.issue_key(db, rag.rag_id, "embed")
    await db.commit()

    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        # active owner — key works
        res = await c.get("/test-embed-auth", headers={"Authorization": f"Bearer {raw}"})
        assert res.status_code == 200

        # suspend owner
        await moderation.suspend_user(db, await _admin(db), user.user_id, "spam")
        db.expire_all()

        # same key → 401
        res = await c.get("/test-embed-auth", headers={"Authorization": f"Bearer {raw}"})
        assert res.status_code == 401


async def test_active_key_works(db, app):
    """Non-suspended owner's key still resolves — no regression."""
    from fastapi import Depends

    from app.models import ApiKey
    from app.routers.metered import key_auth

    embed_dep = key_auth("embed", "인증이 필요해요")

    @app.get("/test-embed-active")
    async def probe(key: ApiKey = Depends(embed_dep)) -> dict:
        return {"ok": True}

    user = await make_user(db, login="keyuser")
    rag = await _rag(db, user.user_id)
    _, raw = await keys.issue_key(db, rag.rag_id, "embed")
    await db.commit()

    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        res = await c.get("/test-embed-active", headers={"Authorization": f"Bearer {raw}"})
        assert res.status_code == 200


# ---------------------------------------------------------------------------
# record_usage: last_used_at is best effort, after the usage commit
# ---------------------------------------------------------------------------


async def test_record_usage_sets_last_used_at(db):
    from app.routers.metered import record_usage

    user = await make_user(db, login="meter1")
    rag = await _rag(db, user.user_id)
    key, _ = await keys.issue_key(db, rag.rag_id, "embed")
    await db.commit()

    assert key.last_used_at is None
    await record_usage(db, key, 100)

    await db.refresh(key)
    assert key.last_used_at is not None


async def test_record_usage_survives_a_failed_last_used_at(db, caplog):
    from sqlalchemy import text

    from app.models import UsageRecord
    from app.routers.metered import record_usage

    user = await make_user(db, login="meter2")
    rag = await _rag(db, user.user_id)
    key, raw = await keys.issue_key(db, rag.rag_id, "embed")
    await db.execute(
        text(
            "CREATE TRIGGER no_key_update BEFORE UPDATE ON api_keys "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
    )
    await db.commit()
    key_id, prefix = key.key_id, key.prefix

    await record_usage(db, key, 42)

    await db.refresh(key)
    assert key.last_used_at is None
    usage = (await db.execute(select(UsageRecord).where(UsageRecord.key_id == key_id))).scalar_one()
    assert (usage.requests, usage.tokens) == (1, 42)
    assert prefix in caplog.text
    assert raw not in caplog.text


# ---------------------------------------------------------------------------
# log_failure: fire-and-forget, never raises
# ---------------------------------------------------------------------------


async def test_log_failure_does_not_raise(sessionmaker):
    user_id = new_id("u_")
    async with sessionmaker() as db:
        from app.models import User

        db.add(User(user_id=user_id, github_id=9999, github_login="fluser", name="fl"))
        await db.commit()

    async with sessionmaker() as db:
        rag = Rag(
            rag_id=new_id("rag_"),
            user_id=user_id,
            name="fl",
            status="draft",
            embedding_mode="obot",
        )
        db.add(rag)
        await db.commit()

    # must not raise, even if the message is long
    await moderation.log_failure(
        sessionmaker, user_id, "upload", "a.csv", "INVALID_FILE", "요청이 너무 많아요", rag.rag_id
    )

    async with sessionmaker() as db:
        q = select(FailureLog).where(FailureLog.user_id == user_id)
        rows = (await db.execute(q)).scalars().all()
    assert len(rows) == 1
    assert rows[0].message == "요청이 너무 많아요"


# ---------------------------------------------------------------------------
# purge_old_failure_logs: keeps recent, removes old
# ---------------------------------------------------------------------------


async def test_purge_keeps_recent_purges_old(db):
    user = await make_user(db, login="purger")
    await db.commit()

    now = utcnow()
    old_log = FailureLog(
        failure_id=new_id("fail_"),
        user_id=user.user_id,
        created_at=now - timedelta(days=91),
        message="old",
        kind="upload",
        target="a.csv",
        code="INVALID_FILE",
    )
    recent_log = FailureLog(
        failure_id=new_id("fail_"),
        user_id=user.user_id,
        created_at=now - timedelta(days=1),
        message="recent",
        kind="upload",
        target="a.csv",
        code="INVALID_FILE",
    )
    db.add_all([old_log, recent_log])
    await db.commit()

    await moderation.purge_old_failure_logs(db)
    await db.commit()

    q = select(FailureLog).where(FailureLog.user_id == user.user_id)
    remaining = (await db.execute(q)).scalars().all()
    assert len(remaining) == 1
    assert remaining[0].message == "recent"
