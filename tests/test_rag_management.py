"""Tests for RAG management + api-key read (spec F-04, F-07, F-08, F-09, F-10; §7.3)."""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.models import ApiKey, Bot, Document, PullRequest, Rag, new_id
from tests.conftest import make_user, sign_in

# ── helpers ────────────────────────────────────────────────────────────────────


async def _make_rag(
    db: AsyncSession,
    user_id: str,
    *,
    name: str = "상품 안내",
    status: str = "draft",
    embedding_mode: str = "obot",
    target: dict | None = None,
) -> Rag:
    rag = Rag(
        rag_id=new_id("rag_"),
        user_id=user_id,
        name=name,
        status=status,
        embedding_mode=embedding_mode,
        target=target,
    )
    db.add(rag)
    await db.flush()
    return rag


async def _make_doc(
    db: AsyncSession,
    rag_id: str,
    *,
    name: str = "상품목록",
    slug: str | None = None,
    changed: bool = False,
    records: int = 10,
) -> Document:
    doc_id = new_id("doc_")
    doc = Document(
        doc_id=doc_id,
        rag_id=rag_id,
        name=name,
        slug=slug or doc_id,
        filename=f"{doc_id}.csv",
        format="csv",
        records=records,
        changed=changed,
    )
    db.add(doc)
    await db.flush()
    return doc


async def _make_pr(
    db: AsyncSession,
    rag_id: str,
    *,
    status: str = "open",
    number: int | None = 42,
) -> PullRequest:
    pr = PullRequest(
        pr_id=new_id("pr_"),
        rag_id=rag_id,
        type="create",
        status=status,
        number=number,
        branch="obot/shop",
        doc_ids=[],
        bot_ids=[],
    )
    db.add(pr)
    await db.flush()
    return pr


async def _make_api_key(db: AsyncSession, rag_id: str) -> tuple[ApiKey, str]:
    return await keys.issue_key(db, rag_id)


# ── DELETE /rags/{rag_id} ──────────────────────────────────────────────────────


async def test_delete_rag_draft_returns_204(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, status="draft")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.delete(f"/rags/{rag.rag_id}")
    assert r.status_code == 204


async def test_delete_rag_with_open_pr_returns_409(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, status="pr_open")
    await _make_pr(db, rag.rag_id, status="open", number=42)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.delete(f"/rags/{rag.rag_id}")
    assert r.status_code == 409
    assert "#42" in r.json()["error"]["message"]


@pytest.mark.parametrize("status", ["merged", "changes_pending", "failed"])
async def test_delete_shipped_rag_releases_name_and_repo(app, db, client, status):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, status=status)
    rag.target_repo_id = 7
    await _make_doc(db, rag.rag_id)
    await _make_pr(db, rag.rag_id, status="merged")
    await _make_api_key(db, rag.rag_id)
    await db.commit()
    si = await sign_in(db, client, user)

    # the wizard's plain DELETE must not drop it
    assert (await si.client.delete(f"/rags/{rag.rag_id}")).status_code == 409
    r = await si.client.delete(f"/rags/{rag.rag_id}?shipped=true")
    assert r.status_code == 204

    again = await _make_rag(db, user.user_id)  # same name, same repo
    again.target_repo_id = 7
    await db.commit()


async def test_delete_shipped_rag_with_bots_returns_409(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, status="merged")
    bot = Bot(
        bot_id=new_id("bot_"),
        user_id=user.user_id,
        rag_id=rag.rag_id,
        name="봇",
        slug="bot",
        doc_ids=[],
    )
    db.add(bot)
    await db.commit()
    si = await sign_in(db, client, user)

    assert (await si.client.delete(f"/rags/{rag.rag_id}?shipped=true")).status_code == 409
    assert (await si.client.delete(f"/bots/{bot.bot_id}")).status_code == 204
    assert (await si.client.delete(f"/rags/{rag.rag_id}?shipped=true")).status_code == 204


async def test_delete_rag_other_user_returns_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id, status="draft")
    await db.commit()

    other = await make_user(db, login="bob")
    await db.commit()
    si = await sign_in(db, client, other)

    r = await si.client.delete(f"/rags/{rag.rag_id}")
    assert r.status_code == 404


async def test_delete_rag_requires_auth(client):
    r = await client.delete("/rags/rag_fake")
    assert r.status_code == 401


# ── PATCH /rags/{rag_id} ──────────────────────────────────────────────────────


async def test_patch_rag_name_returns_suggested_branch(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.patch(f"/rags/{rag.rag_id}", json={"name": "상품 안내"})
    assert r.status_code == 200
    data = r.json()
    assert data["rag_id"] == rag.rag_id
    assert data["name"] == "상품 안내"
    assert data["suggested_branch"].startswith("obot/")


async def test_patch_rag_name_romanizes_korean(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.patch(f"/rags/{rag.rag_id}", json={"name": "배송 정책"})
    assert r.status_code == 200
    assert r.json()["suggested_branch"].startswith("obot/")
    assert r.json()["suggested_branch"] != "obot/"


async def test_patch_rag_name_duplicate_returns_409(app, db, client):
    user = await make_user(db)
    await _make_rag(db, user.user_id, name="기존 이름")
    rag2 = await _make_rag(db, user.user_id, name="다른 이름")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.patch(f"/rags/{rag2.rag_id}", json={"name": "기존 이름"})
    assert r.status_code == 409


async def test_patch_rag_name_requires_auth(client):
    r = await client.patch("/rags/rag_fake", json={"name": "x"})
    assert r.status_code == 401


# ── GET /rags ─────────────────────────────────────────────────────────────────


async def test_list_rags_empty(app, db, client):
    user = await make_user(db)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get("/rags")
    assert r.status_code == 200
    data = r.json()
    assert data["rag_count"] == 0
    assert data["document_count"] == 0
    assert data["rags"] == []


async def test_list_rags_returns_counts_and_fields(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(
        db,
        user.user_id,
        name="상품 안내",
        status="pr_open",
        target={"repo": "acme/shop", "base_branch": "main", "head_branch": "obot/shop"},
    )
    await _make_doc(db, rag.rag_id)
    await _make_doc(db, rag.rag_id)
    await _make_pr(db, rag.rag_id, status="open", number=7)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get("/rags")
    assert r.status_code == 200
    data = r.json()
    assert data["rag_count"] == 1
    assert data["document_count"] == 2
    assert len(data["rags"]) == 1
    item = data["rags"][0]
    assert item["rag_id"] == rag.rag_id
    assert item["name"] == "상품 안내"
    assert item["document_count"] == 2
    assert item["embedding_mode"] == "obot"
    assert item["repo"] == "acme/shop"
    assert item["status"] == "pr_open"
    assert item["pr_number"] == 7
    assert "updated_at" in item


async def test_list_rags_requires_auth(client):
    r = await client.get("/rags")
    assert r.status_code == 401


# ── GET /rags/{rag_id} ────────────────────────────────────────────────────────


async def test_get_rag_detail(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, name="테스트")
    doc = await _make_doc(db, rag.rag_id, name="상품목록", slug="products", changed=True)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get(f"/rags/{rag.rag_id}")
    assert r.status_code == 200
    data = r.json()
    assert data["rag_id"] == rag.rag_id
    assert data["name"] == "테스트"
    assert data["pending_changes"] == 1
    assert len(data["documents"]) == 1
    d = data["documents"][0]
    assert d["doc_id"] == doc.doc_id
    assert d["slug"] == "products"
    assert d["changed"] is True
    assert d["endpoint"] == "/obot/rag/products/chat"


async def test_get_rag_detail_no_pending_changes(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    await _make_doc(db, rag.rag_id, changed=False)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get(f"/rags/{rag.rag_id}")
    assert r.status_code == 200
    assert r.json()["pending_changes"] == 0


async def test_get_rag_detail_other_user_returns_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id)
    await db.commit()
    other = await make_user(db, login="bob")
    await db.commit()
    si = await sign_in(db, client, other)

    r = await si.client.get(f"/rags/{rag.rag_id}")
    assert r.status_code == 404


async def test_get_rag_detail_requires_auth(client):
    r = await client.get("/rags/rag_fake")
    assert r.status_code == 401


# ── GET /rags/{rag_id}/summary ────────────────────────────────────────────────


async def test_get_rag_summary_obot_includes_key_value(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="obot")
    _, raw_key = await keys.issue_key(db, rag.rag_id)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get(f"/rags/{rag.rag_id}/summary")
    assert r.status_code == 200
    data = r.json()
    assert raw_key in data["env_text"]
    assert "OBOT_EMBED_KEY=" + raw_key in data["env_text"]
    assert "ANTHROPIC_API_KEY=" in data["env_text"]
    assert "OPENAI_API_KEY=" in data["env_text"]
    assert "GEMINI_API_KEY=" in data["env_text"]
    assert "OBOT_LLM_KEY=" in data["env_text"]


async def test_get_rag_summary_user_mode_has_empty_embed_vars(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(
        db,
        user.user_id,
        embedding_mode="user",
    )
    rag.embedding_provider = "openai"
    rag.embedding_model = "text-embedding-3-small"
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get(f"/rags/{rag.rag_id}/summary")
    assert r.status_code == 200
    data = r.json()
    env = data["env_text"]
    assert "EMBED_BASE_URL=" in env
    assert "EMBED_API_KEY=" in env
    assert "EMBED_MODEL=text-embedding-3-small" in env
    assert "ANTHROPIC_API_KEY=" in env
    assert "OBOT_LLM_KEY=" in env


async def test_get_rag_summary_other_user_returns_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id)
    await db.commit()
    other = await make_user(db, login="bob")
    await db.commit()
    si = await sign_in(db, client, other)

    r = await si.client.get(f"/rags/{rag.rag_id}/summary")
    assert r.status_code == 404


# ── PATCH /rags/{rag_id}/documents/{doc_id} ───────────────────────────────────


async def test_patch_document_name_slug_immutable(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    doc = await _make_doc(db, rag.rag_id, name="상품목록", slug="products")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.patch(
        f"/rags/{rag.rag_id}/documents/{doc.doc_id}",
        json={"name": "자주 묻는 질문"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["doc_id"] == doc.doc_id
    assert data["name"] == "자주 묻는 질문"
    assert data["slug"] == "products"


async def test_patch_document_name_other_user_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id)
    doc = await _make_doc(db, rag.rag_id)
    await db.commit()
    other = await make_user(db, login="bob")
    await db.commit()
    si = await sign_in(db, client, other)

    r = await si.client.patch(
        f"/rags/{rag.rag_id}/documents/{doc.doc_id}",
        json={"name": "새 이름"},
    )
    assert r.status_code == 404


async def test_patch_document_name_wrong_rag_404(app, db, client):
    user = await make_user(db)
    rag1 = await _make_rag(db, user.user_id, name="rag1")
    rag2 = await _make_rag(db, user.user_id, name="rag2")
    doc = await _make_doc(db, rag2.rag_id)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.patch(
        f"/rags/{rag1.rag_id}/documents/{doc.doc_id}",
        json={"name": "새 이름"},
    )
    assert r.status_code == 404


# ── GET /rags/{rag_id}/api-key ────────────────────────────────────────────────


async def test_get_api_key_obot_mode(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="obot")
    _, raw_key = await keys.issue_key(db, rag.rag_id)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get(f"/rags/{rag.rag_id}/api-key")
    assert r.status_code == 200
    data = r.json()
    assert data["env_name"] == "OBOT_EMBED_KEY"
    assert data["key"] == raw_key
    assert "created_at" in data


async def test_get_api_key_user_mode_returns_404(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="user")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get(f"/rags/{rag.rag_id}/api-key")
    assert r.status_code == 404


async def test_get_api_key_no_active_key_returns_404(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="obot")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.get(f"/rags/{rag.rag_id}/api-key")
    assert r.status_code == 404


async def test_get_api_key_other_user_returns_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id, embedding_mode="obot")
    await keys.issue_key(db, rag.rag_id)
    await db.commit()
    other = await make_user(db, login="bob")
    await db.commit()
    si = await sign_in(db, client, other)

    r = await si.client.get(f"/rags/{rag.rag_id}/api-key")
    assert r.status_code == 404


async def test_get_api_key_requires_auth(client):
    r = await client.get("/rags/rag_fake/api-key")
    assert r.status_code == 401


# ── POST /rags/{rag_id}/api-key/rotate ────────────────────────────────────────


async def test_rotate_api_key_revokes_old_and_returns_new(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="obot")
    old, old_raw = await keys.issue_key(db, rag.rag_id)
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.post(f"/rags/{rag.rag_id}/api-key/rotate")
    assert r.status_code == 200
    data = r.json()
    assert data["revoked_key_prefix"] == old.prefix
    assert data["key"].startswith(keys.KEY_PREFIX) and data["key"] != old_raw
    assert await keys.verify_embed_key(db, old_raw) is None
    assert (await keys.verify_embed_key(db, data["key"])).rag_id == rag.rag_id
    assert (await si.client.get(f"/rags/{rag.rag_id}/api-key")).json()["key"] == data["key"]


async def test_rotate_api_key_twice_keeps_one_active_key(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="obot")
    await keys.issue_key(db, rag.rag_id)
    await db.commit()
    si = await sign_in(db, client, user)

    first = (await si.client.post(f"/rags/{rag.rag_id}/api-key/rotate")).json()
    second = (await si.client.post(f"/rags/{rag.rag_id}/api-key/rotate")).json()
    assert second["revoked_key_prefix"] == first["key"][: keys.SHOWN_PREFIX_LEN]
    assert await keys.verify_embed_key(db, first["key"]) is None
    assert (await keys.active_key(db, rag.rag_id)) is not None


async def test_rotate_api_key_without_active_key_issues_one(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="obot")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.post(f"/rags/{rag.rag_id}/api-key/rotate")
    assert r.status_code == 200
    assert r.json()["revoked_key_prefix"] is None


async def test_rotate_api_key_user_mode_returns_404(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="user")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.post(f"/rags/{rag.rag_id}/api-key/rotate")
    assert r.status_code == 404
    assert await keys.active_key(db, rag.rag_id) is None


async def test_rotate_api_key_other_user_returns_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id, embedding_mode="obot")
    _, raw = await keys.issue_key(db, rag.rag_id)
    await db.commit()
    other = await make_user(db, login="bob")
    await db.commit()
    si = await sign_in(db, client, other)

    r = await si.client.post(f"/rags/{rag.rag_id}/api-key/rotate")
    assert r.status_code == 404
    assert await keys.verify_embed_key(db, raw) is not None


async def test_rotate_api_key_requires_csrf(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="obot")
    await keys.issue_key(db, rag.rag_id)
    await db.commit()
    si = await sign_in(db, client, user)
    del si.client.headers["X-OBot-CSRF"]

    r = await si.client.post(f"/rags/{rag.rag_id}/api-key/rotate")
    assert r.status_code == 403


# ── LLM key (F-10, #43) ───────────────────────────────────────────────────────


async def test_llm_key_is_issued_once_in_either_embedding_mode(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="user")
    await db.commit()
    si = await sign_in(db, client, user)

    first = await si.client.post(f"/rags/{rag.rag_id}/llm-key")
    again = await si.client.post(f"/rags/{rag.rag_id}/llm-key")
    assert first.status_code == 200 and first.json()["env_name"] == "OBOT_LLM_KEY"
    assert first.json()["key"].startswith("obk_llm_")
    assert again.json()["key"] == first.json()["key"]  # returns the active key, no second one
    got = await si.client.get(f"/rags/{rag.rag_id}/api-key", params={"kind": "llm"})
    assert got.status_code == 200 and got.json()["key"] == first.json()["key"]


async def test_llm_key_of_other_users_rag_is_404(app, db, client):
    owner = await make_user(db)
    rag = await _make_rag(db, owner.user_id)
    await db.commit()
    si = await sign_in(db, client, await make_user(db, login="bob"))
    assert (await si.client.post(f"/rags/{rag.rag_id}/llm-key")).status_code == 404


async def test_rotate_only_touches_its_own_kind(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="obot")
    _, embed_raw = await keys.issue_key(db, rag.rag_id)
    llm_key, llm_raw = await keys.issue_key(db, rag.rag_id, "llm")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.post(f"/rags/{rag.rag_id}/api-key/rotate", params={"kind": "llm"})
    assert r.status_code == 200 and r.json()["revoked_key_prefix"] == llm_key.prefix
    assert r.json()["key"].startswith("obk_llm_")
    assert await keys.verify_key(db, llm_raw, "llm") is None
    assert await keys.verify_key(db, embed_raw, "embed") is not None


async def test_llm_key_survives_embedding_mode_change_and_fills_env_text(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="obot")
    await keys.issue_key(db, rag.rag_id)
    _, llm_raw = await keys.issue_key(db, rag.rag_id, "llm")
    await db.commit()
    si = await sign_in(db, client, user)

    r = await si.client.put(
        f"/rags/{rag.rag_id}/embedding",
        json={"embedding_mode": "user", "provider": "openai", "model": "text-embedding-3-small"},
    )
    assert r.status_code == 200
    assert await keys.verify_key(db, llm_raw, "llm") is not None
    env_text = (await si.client.get(f"/rags/{rag.rag_id}/summary")).json()["env_text"]
    assert f"OBOT_LLM_KEY={llm_raw}" in env_text


async def test_embed_key_lookup_in_user_mode_is_still_404(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id, embedding_mode="user")
    await keys.issue_key(db, rag.rag_id, "llm")
    await db.commit()
    si = await sign_in(db, client, user)
    assert (await si.client.get(f"/rags/{rag.rag_id}/api-key")).status_code == 404
    r = await si.client.post(f"/rags/{rag.rag_id}/api-key/rotate", params={"kind": "embed"})
    assert r.status_code == 404


async def test_unknown_key_kind_is_400(app, db, client):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    await db.commit()
    si = await sign_in(db, client, user)
    r = await si.client.get(f"/rags/{rag.rag_id}/api-key", params={"kind": "admin"})
    assert r.status_code == 400
