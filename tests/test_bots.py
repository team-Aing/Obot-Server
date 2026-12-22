"""Tests for POST/GET/GET/DELETE /bots (spec F-12, F-13; §7.3 #26 #27 #28 #30)."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Bot, Document, PullRequest, Rag, new_id
from app.routers import bots as bots_api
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


async def test_create_bot_limit_exceeded_returns_409(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    for i in range(3):
        await _make_bot(db, rag.rag_id, user.user_id, slug=f"bot-{i}")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.post(
        "/bots",
        json={
            "name": "봇4",
            "slug": "bot-4",
            "rag_id": rag.rag_id,
            "doc_ids": [],
            "system_prompt": "x",
        },  # noqa: E501
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "BOT_LIMIT"


async def test_create_bot_limit_does_not_apply_to_admin(app, db, client):
    user = await make_user(db, role="admin")
    rag = await _make_rag(db, user.user_id)
    doc = await _make_doc(db, rag.rag_id)
    for i in range(3):
        await _make_bot(db, rag.rag_id, user.user_id, slug=f"bot-{i}")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.post(
        "/bots",
        json={
            "name": "봇4",
            "slug": "bot-4",
            "rag_id": rag.rag_id,
            "doc_ids": [doc.doc_id],
            "system_prompt": "x",
        },  # noqa: E501
    )
    assert r.status_code == 201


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

    r = await si.client.delete(f"/bots/{bot.bot_id}?with_data=true")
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


# ── PATCH /bots/{bot_id} ───────────────────────────────────────────────────────


async def _bot_setup(db, client, *, status="merged"):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    doc = await _make_doc(db, rag.rag_id)
    bot = await _make_bot(db, rag.rag_id, user.user_id, status=status, doc_ids=[doc.doc_id])
    await db.commit()
    si = await sign_in(db, client, user)
    return si, rag, doc, bot


async def test_patch_bot_updates_fields_and_marks_shipped_bot_modified(app, db, client):
    si, rag, _, bot = await _bot_setup(db, client)
    doc2 = await _make_doc(db, rag.rag_id, name="FAQ")
    await db.commit()
    r = await si.client.patch(
        f"/bots/{bot.bot_id}",
        json={"system_prompt": "새 프롬프트", "tone": "polite", "doc_ids": [doc2.doc_id]},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["system_prompt"] == "새 프롬프트" and data["tone"] == "polite"
    assert data["doc_ids"] == [doc2.doc_id]
    assert data["status"] == "modified"
    assert data["name"] == "쇼핑 도우미" and data["slug"] == "shopping"  # untouched


async def test_patch_draft_bot_stays_draft(app, db, client):
    si, _, _, bot = await _bot_setup(db, client, status="draft")
    r = await si.client.patch(f"/bots/{bot.bot_id}", json={"name": "새 이름"})
    assert r.status_code == 200 and r.json()["status"] == "draft"


async def test_patch_bot_doc_from_another_rag_is_400(app, db, client):
    si, _, _, bot = await _bot_setup(db, client)
    other_rag = await _make_rag(db, si.user.user_id, name="다른 RAG")
    other_doc = await _make_doc(db, other_rag.rag_id)
    await db.commit()
    r = await si.client.patch(f"/bots/{bot.bot_id}", json={"doc_ids": [other_doc.doc_id]})
    assert r.status_code == 400


async def test_patch_bot_rejects_bad_input(app, db, client):
    si, _, _, bot = await _bot_setup(db, client)
    for body in (
        {"doc_ids": []},
        {"name": None},
        {"system_prompt": None},
        {"tone": "angry"},
        {"slug": "other"},
        {"system_prompt": "x" * 10_001},
    ):
        r = await si.client.patch(f"/bots/{bot.bot_id}", json=body)
        assert r.status_code == 400, body
    await db.refresh(bot)
    assert bot.status == "merged"


async def test_patch_bot_can_clear_optional_fields(app, db, client):
    si, _, _, bot = await _bot_setup(db, client)
    r = await si.client.patch(f"/bots/{bot.bot_id}", json={"role": None})
    assert r.status_code == 200 and r.json()["role"] is None


async def test_patch_bot_empty_body_changes_nothing(app, db, client):
    si, _, _, bot = await _bot_setup(db, client)
    r = await si.client.patch(f"/bots/{bot.bot_id}", json={})
    assert r.status_code == 200 and r.json()["status"] == "merged"


async def test_patch_bot_while_pr_is_creating_is_409(app, db, client):
    si, rag, _, bot = await _bot_setup(db, client)
    await _make_pr(db, rag.rag_id, status="creating", number=None)
    await db.commit()
    r = await si.client.patch(f"/bots/{bot.bot_id}", json={"name": "x"})
    assert r.status_code == 409


async def test_patch_other_users_bot_is_404(app, db, client):
    _, _, _, bot = await _bot_setup(db, client)
    other = await sign_in(db, client, await make_user(db, login="bob"))
    r = await other.client.patch(f"/bots/{bot.bot_id}", json={"name": "x"})
    assert r.status_code == 404


async def test_create_bot_rejects_unknown_tone(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    doc = await _make_doc(db, rag.rag_id)
    await db.commit()
    si = await sign_in(db, client, user)
    body = {"name": "b", "slug": "b", "rag_id": rag.rag_id, "doc_ids": [doc.doc_id], "tone": "x"}
    assert (await si.client.post("/bots", json=body)).status_code == 400


async def test_patch_bot_with_same_values_stays_merged(app, db, client):
    si, _, _, bot = await _bot_setup(db, client)
    r = await si.client.patch(f"/bots/{bot.bot_id}", json={"name": "쇼핑 도우미"})
    assert r.status_code == 200 and r.json()["status"] == "merged"


async def test_patch_reads_the_bot_status_after_taking_the_lock(
    app, db, client, sessionmaker, monkeypatch
):
    si, _, _, bot = await _bot_setup(db, client, status="draft")
    real_lock = bots_api.lock_for_write

    async def job_ships_it_first(session, rag):  # the PR job commits pr_open while we wait
        async with sessionmaker() as job:
            (await job.get(Bot, bot.bot_id)).status = "pr_open"
            await job.commit()
        return await real_lock(session, rag)

    monkeypatch.setattr(bots_api, "lock_for_write", job_ships_it_first)
    r = await si.client.patch(f"/bots/{bot.bot_id}", json={"name": "새 이름"})
    assert r.json()["status"] == "modified"


async def test_bot_values_that_would_break_the_pr_are_rejected_on_input(app, db, client):
    """Slug becomes a repo path, language goes into bot.md front matter, the prompt is committed:
    bad values are 400 at create/edit time, not a failed PR job later."""
    si, rag, doc, bot = await _bot_setup(db, client)
    base = {"name": "b", "slug": "ok", "rag_id": rag.rag_id, "doc_ids": [doc.doc_id]}
    for bad in (
        {"slug": "../../app/main"},
        {"slug": "Shop"},
        {"language": "ko\n---\nslug: x"},
        {"system_prompt": "키는 sk-ant-api03-abcdefghijklmnop 야"},
    ):
        assert (await si.client.post("/bots", json=base | bad)).status_code == 400, bad
    for bad in ({"language": "ko\nx"}, {"system_prompt": "obk_live_abcdef"}):
        r = await si.client.patch(f"/bots/{bot.bot_id}", json=bad)
        assert r.status_code == 400, bad
    ok = await si.client.post("/bots", json=base | {"language": "en-US"})
    assert ok.status_code == 201


async def test_delete_bot_while_pr_is_creating_is_409(app, db, client):
    si, rag, _, bot = await _bot_setup(db, client)
    await _make_pr(db, rag.rag_id, status="creating", number=None)
    await db.commit()
    assert (await si.client.delete(f"/bots/{bot.bot_id}")).status_code == 409
    assert await db.get(Bot, bot.bot_id) is not None


async def test_ordinary_words_are_not_mistaken_for_keys(app, db, client):
    si, _, _, bot = await _bot_setup(db, client)
    for prompt in ("risk-assessment 결과를 알려줘", "desk-reservation 문의", "task_management"):
        r = await si.client.patch(f"/bots/{bot.bot_id}", json={"system_prompt": prompt})
        assert r.status_code == 200, prompt
