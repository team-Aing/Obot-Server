"""Tests for POST/GET/GET/DELETE /bots (spec F-12, F-13; §7.3 #26 #27 #28 #30)."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Bot, Document, PullRequest, Rag, new_id
from tests.conftest import make_user, sign_in

# ── helpers ────────────────────────────────────────────────────────────────────


async def _make_rag(
    db: AsyncSession,
    user_id: str,
    *,
    name: str = "상품 안내",
    target: dict | None = None,
) -> Rag:
    rag = Rag(
        rag_id=new_id("rag_"),
        user_id=user_id,
        name=name,
        status="draft",
        embedding_mode="obot",
        target=target,
    )
    db.add(rag)
    await db.flush()
    return rag


async def _make_doc(db: AsyncSession, rag_id: str, *, name: str = "상품목록") -> Document:
    doc_id = new_id("doc_")
    doc = Document(
        doc_id=doc_id,
        rag_id=rag_id,
        name=name,
        slug=doc_id,
        filename=f"{doc_id}.csv",
        format="csv",
        records=5,
    )
    db.add(doc)
    await db.flush()
    return doc


async def _make_bot(
    db: AsyncSession,
    rag_id: str,
    user_id: str,
    *,
    name: str = "쇼핑 도우미",
    slug: str = "shopping",
    status: str = "draft",
    doc_ids: list[str] | None = None,
) -> Bot:
    bot = Bot(
        bot_id=new_id("bot_"),
        user_id=user_id,
        rag_id=rag_id,
        name=name,
        slug=slug,
        doc_ids=doc_ids or [],
        system_prompt="안녕하세요",
        status=status,
    )
    db.add(bot)
    await db.flush()
    return bot


async def _make_pr(
    db: AsyncSession,
    rag_id: str,
    *,
    status: str = "open",
    number: int | None = 5,
    bot_ids: list[str] | None = None,
) -> PullRequest:
    pr = PullRequest(
        pr_id=new_id("pr_"),
        rag_id=rag_id,
        type="bot",
        status=status,
        number=number,
        branch="obot/shop",
        doc_ids=[],
        bot_ids=bot_ids or [],
    )
    db.add(pr)
    await db.flush()
    return pr


# ── POST /bots ─────────────────────────────────────────────────────────────────


async def test_create_bot_returns_201(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    doc = await _make_doc(db, rag.rag_id)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.post(
        "/bots",
        json={
            "name": "쇼핑 도우미",
            "slug": "shopping",
            "rag_id": rag.rag_id,
            "doc_ids": [doc.doc_id],
            "system_prompt": "안녕",
        },
    )
    assert r.status_code == 201
    data = r.json()
    assert data["name"] == "쇼핑 도우미"
    assert data["slug"] == "shopping"
    assert data["status"] == "draft"
    assert data["endpoint"] == "/obot/bots/shopping/chat"
    assert "bot_id" in data


async def test_create_bot_invalid_doc_ids_returns_400(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.post(
        "/bots",
        json={
            "name": "봇",
            "slug": "bot",
            "rag_id": rag.rag_id,
            "doc_ids": ["doc_doesnotexist"],
            "system_prompt": "x",
        },
    )
    assert r.status_code == 400


async def test_create_bot_duplicate_slug_returns_409(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    await _make_bot(db, rag.rag_id, user.user_id, slug="shopping")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.post(
        "/bots",
        json={
            "name": "다른 봇",
            "slug": "shopping",
            "rag_id": rag.rag_id,
            "doc_ids": [],
            "system_prompt": "x",
        },
    )
    assert r.status_code == 409


async def test_create_bot_other_user_rag_returns_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id)
    await db.commit()
    other = await make_user(db, login="bob")
    await db.commit()
    si = await sign_in(db, client, other)

    r = await si.client.post(
        "/bots",
        json={
            "name": "봇",
            "slug": "bot",
            "rag_id": rag.rag_id,
            "doc_ids": [],
            "system_prompt": "x",
        },
    )
    assert r.status_code == 404


async def test_create_bot_requires_auth(client):
    r = await client.post(
        "/bots", json={"name": "x", "slug": "x", "rag_id": "r", "doc_ids": [], "system_prompt": "x"}
    )  # noqa: E501
    assert r.status_code == 401


# ── GET /bots ─────────────────────────────────────────────────────────────────


async def test_list_bots_empty(app, db, client):
    user = await make_user(db)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get("/bots")
    assert r.status_code == 200
    data = r.json()
    assert data["pending_count"] == 0
    assert data["bots"] == []


async def test_list_bots_returns_fields(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(
        db,
        user.user_id,
        name="상품 안내",
        target={"repo": "acme/shop", "base_branch": "main", "head_branch": "obot/shop"},
    )
    doc = await _make_doc(db, rag.rag_id, name="상품목록")
    bot = await _make_bot(db, rag.rag_id, user.user_id, doc_ids=[doc.doc_id], status="modified")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get("/bots")
    assert r.status_code == 200
    data = r.json()
    assert data["pending_count"] == 1
    assert len(data["bots"]) == 1
    b = data["bots"][0]
    assert b["bot_id"] == bot.bot_id
    assert b["rag_name"] == "상품 안내"
    assert "상품목록" in b["documents"]
    assert b["repo"] == "acme/shop"
    assert b["status"] == "modified"
    assert b["endpoint"] == f"/obot/bots/{bot.slug}/chat"


async def test_list_bots_pr_number(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    bot = await _make_bot(db, rag.rag_id, user.user_id, status="pr_open")
    pr = await _make_pr(db, rag.rag_id, status="open", number=7, bot_ids=[bot.bot_id])
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get("/bots")
    assert r.status_code == 200
    data = r.json()
    assert data["pending_count"] == 0  # pr_open is not pending
    b = data["bots"][0]
    assert b["pr_number"] == pr.number


async def test_list_bots_requires_auth(client):
    r = await client.get("/bots")
    assert r.status_code == 401


# ── GET /bots/{bot_id} ────────────────────────────────────────────────────────


async def test_get_bot_detail(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    doc = await _make_doc(db, rag.rag_id)
    bot = await _make_bot(db, rag.rag_id, user.user_id, doc_ids=[doc.doc_id])
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get(f"/bots/{bot.bot_id}")
    assert r.status_code == 200
    data = r.json()
    assert data["bot_id"] == bot.bot_id
    assert data["rag_id"] == rag.rag_id
    assert data["doc_ids"] == [doc.doc_id]
    assert "updated_at" in data


async def test_get_bot_other_user_returns_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id)
    bot = await _make_bot(db, rag.rag_id, owner.user_id)
    await db.commit()
    other = await make_user(db, login="bob")
    await db.commit()
    si = await sign_in(db, client, other)

    r = await si.client.get(f"/bots/{bot.bot_id}")
    assert r.status_code == 404


async def test_get_bot_requires_auth(client):
    r = await client.get("/bots/bot_fake")
    assert r.status_code == 401


# ── DELETE /bots/{bot_id} ─────────────────────────────────────────────────────


async def test_delete_bot_returns_204(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    bot = await _make_bot(db, rag.rag_id, user.user_id)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.delete(f"/bots/{bot.bot_id}")
    assert r.status_code == 204


async def test_delete_bot_other_user_returns_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id)
    bot = await _make_bot(db, rag.rag_id, owner.user_id)
    await db.commit()
    other = await make_user(db, login="bob")
    await db.commit()
    si = await sign_in(db, client, other)

    r = await si.client.delete(f"/bots/{bot.bot_id}")
    assert r.status_code == 404


async def test_delete_bot_requires_auth(client):
    r = await client.delete("/bots/bot_fake")
    assert r.status_code == 401
