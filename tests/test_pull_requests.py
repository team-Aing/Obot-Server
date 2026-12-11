"""Tests for GET /pull-requests/{pr_id} (spec F-07; §7.3 #16)."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PullRequest, Rag, new_id
from tests.conftest import make_user, sign_in


async def _make_rag(db: AsyncSession, user_id: str) -> Rag:
    rag = Rag(
        rag_id=new_id("rag_"),
        user_id=user_id,
        name="shop",
        status="pr_open",
        embedding_mode="obot",
    )
    db.add(rag)
    await db.flush()
    return rag


async def _make_pr(
    db: AsyncSession,
    rag_id: str,
    *,
    status: str = "open",
    number: int | None = 12,
    url: str | None = "https://github.com/acme/shop/pull/12",
    branch: str = "obot/shop",
) -> PullRequest:
    pr = PullRequest(
        pr_id=new_id("pr_"),
        rag_id=rag_id,
        type="create",
        status=status,
        number=number,
        url=url,
        branch=branch,
        doc_ids=[],
        bot_ids=[],
        mergeable=True,
    )
    db.add(pr)
    await db.flush()
    return pr


async def test_get_pr_returns_detail(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    pr = await _make_pr(db, rag.rag_id)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get(f"/pull-requests/{pr.pr_id}")
    assert r.status_code == 200
    data = r.json()
    assert data["pr_id"] == pr.pr_id
    assert data["status"] == "open"
    assert data["number"] == 12
    assert data["url"] == "https://github.com/acme/shop/pull/12"
    assert data["branch"] == "obot/shop"
    assert data["mergeable"] is True


async def test_get_pr_other_user_returns_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id)
    pr = await _make_pr(db, rag.rag_id)
    await db.commit()
    other = await make_user(db, login="bob")
    await db.commit()
    si = await sign_in(db, client, other)

    r = await si.client.get(f"/pull-requests/{pr.pr_id}")
    assert r.status_code == 404


async def test_get_pr_missing_returns_404(app, db, client):
    user = await make_user(db)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get("/pull-requests/pr_doesnotexist")
    assert r.status_code == 404


async def test_get_pr_requires_auth(client):
    r = await client.get("/pull-requests/pr_fake")
    assert r.status_code == 401
