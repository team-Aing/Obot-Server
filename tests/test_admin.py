"""F-16 admin dashboard: GET /admin/stats, GET /admin/recent; non-admin → 403."""

from datetime import timedelta

import pytest

from app.models import (
    ApiKey,
    Bot,
    Document,
    PullRequest,
    Rag,
    UsageRecord,
    User,
    new_id,
    utcnow,
)
from tests.conftest import make_user, sign_in


async def _seed(db, owner: User, *, age_days: int, name: str = "상품 안내", docs: int = 1):
    at = utcnow() - timedelta(days=age_days)
    rag = Rag(
        rag_id=new_id("rag_"),
        user_id=owner.user_id,
        name=name,
        embedding_mode="obot",
        created_at=at,
    )
    db.add(rag)
    await db.flush()
    for i in range(docs):
        db.add(
            Document(
                doc_id=new_id("doc_"),
                rag_id=rag.rag_id,
                name=f"d{i}",
                slug=f"d{i}",
                filename=f"d{i}.csv",
                format="csv",
                created_at=at,
            )
        )
    db.add(
        Bot(
            bot_id=new_id("bot_"),
            user_id=owner.user_id,
            rag_id=rag.rag_id,
            name=f"{name} 봇",
            slug="bot",
            created_at=at,
        )
    )
    db.add(
        PullRequest(
            pr_id=new_id("pr_"), rag_id=rag.rag_id, type="create", branch="obot/x", created_at=at
        )
    )
    key = ApiKey(
        key_id=new_id("key_"),
        rag_id=rag.rag_id,
        prefix="obk_live_ab",
        key_hash=new_id("h"),
        key_encrypted="x",
        active_rag_id=rag.rag_id,
    )
    db.add(key)
    await db.flush()
    db.add(UsageRecord(key_id=key.key_id, day=at.date(), requests=1, tokens=1000))
    await db.commit()
    return rag


@pytest.mark.parametrize("path", ["/admin/stats", "/admin/recent"])
async def test_non_admin_forbidden(user_client, path):
    res = await user_client.client.get(path)
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.parametrize("path", ["/admin/stats", "/admin/recent"])
async def test_anonymous_unauthorized(client, path):
    assert (await client.get(path)).status_code == 401


async def test_stats_counts_by_period(db, admin_client):
    owner = await make_user(db, login="lkw-k")
    await _seed(db, owner, age_days=1, docs=2)  # in 7d, 30d, all
    await _seed(db, owner, age_days=20, name="FAQ")  # in 30d, all
    await _seed(db, owner, age_days=100, name="옛날")  # all only

    c = admin_client.client
    week = (await c.get("/admin/stats", params={"period": "7d"})).json()
    month = (await c.get("/admin/stats", params={"period": "30d"})).json()
    total = (await c.get("/admin/stats", params={"period": "all"})).json()

    # users: owner + admin, both created now
    assert week == {
        "period": "7d",
        "users": 2,
        "rags": 1,
        "documents": 2,
        "bots": 1,
        "pull_requests": 1,
        "embedding_tokens": 1000,
    }
    assert month == {
        "period": "30d",
        "users": 2,
        "rags": 2,
        "documents": 3,
        "bots": 2,
        "pull_requests": 2,
        "embedding_tokens": 2000,
    }
    assert (total["rags"], total["documents"], total["bots"], total["pull_requests"]) == (
        3,
        4,
        3,
        3,
    )
    assert total["embedding_tokens"] == 3000


async def test_stats_defaults_to_30d_and_empty_is_zero(admin_client):
    res = await admin_client.client.get("/admin/stats")
    assert res.status_code == 200
    body = res.json()
    assert body["period"] == "30d"
    assert body["embedding_tokens"] == 0
    assert body["rags"] == 0


async def test_stats_rejects_unknown_period(admin_client):
    res = await admin_client.client.get("/admin/stats", params={"period": "1y"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_recent_lists_newest_first_with_counts(db, admin_client):
    owner = await make_user(db, login="lkw-k")
    await _seed(db, owner, age_days=5, name="오래된", docs=1)
    await _seed(db, owner, age_days=0, name="상품 안내", docs=3)

    res = await admin_client.client.get("/admin/recent")
    assert res.status_code == 200
    body = res.json()
    first = body["rags"][0]
    assert first["name"] == "상품 안내"
    assert first["user"] == "lkw-k"
    assert first["document_count"] == 3
    assert first["embedding_mode"] == "obot"
    assert first["created_at"].endswith("Z")
    assert [r["name"] for r in body["rags"]] == ["상품 안내", "오래된"]
    assert body["bots"][0] == {
        "name": "상품 안내 봇",
        "user": "lkw-k",
        "rag_name": "상품 안내",
        "created_at": body["bots"][0]["created_at"],
    }


async def test_recent_limit_and_user_label(db, client):
    admin = await make_user(db, login="root", role="admin")
    named_user = User(user_id=new_id("u_"), name="신민기")  # no github_login → name shown
    db.add(named_user)
    await db.flush()
    for i in range(3):
        await _seed(db, named_user, age_days=i, name=f"r{i}")
    signed = await sign_in(db, client, admin)

    body = (await signed.client.get("/admin/recent", params={"limit": 2})).json()
    assert len(body["rags"]) == 2
    assert len(body["bots"]) == 2
    assert body["rags"][0]["user"] == "신민기"

    for bad in (0, 51):
        res = await signed.client.get("/admin/recent", params={"limit": bad})
        assert res.status_code == 400


async def test_recent_includes_unnamed_draft(db, admin_client):
    owner = await make_user(db, login="lkw-k")
    db.add(Rag(rag_id=new_id("rag_"), user_id=owner.user_id, embedding_mode="user"))
    await db.commit()

    rags = (await admin_client.client.get("/admin/recent")).json()["rags"]
    assert rags[0]["name"] is None
    assert rags[0]["document_count"] == 0
    assert rags[0]["embedding_mode"] == "user"
