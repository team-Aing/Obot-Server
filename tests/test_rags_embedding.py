"""F-04 RAG wizard ① — POST /rags (#6), PUT /rags/{id}/embedding (#7)."""

import pytest
from sqlalchemy import select

from app import keys
from app.models import ApiKey, Rag
from tests.conftest import make_user, sign_in


async def _keys(db, rag_id: str) -> list[ApiKey]:
    db.expire_all()
    return list((await db.execute(select(ApiKey).where(ApiKey.rag_id == rag_id))).scalars())


async def test_create_obot_rag_issues_encrypted_key(db, user_client):
    res = await user_client.client.post("/rags", json={"embedding_mode": "obot"})
    assert res.status_code == 201
    body = res.json()
    assert body["status"] == "draft"
    assert body["embedding_mode"] == "obot"
    assert body["rag_id"].startswith("rag_")

    rag = await db.get(Rag, body["rag_id"])
    assert rag.user_id == user_client.user.user_id
    (key,) = await _keys(db, rag.rag_id)
    raw = keys.decrypt(key)
    assert raw.startswith("obk_live_")
    assert raw not in key.key_encrypted  # stored encrypted, not plain
    assert key.prefix == raw[: keys.SHOWN_PREFIX_LEN]
    assert (await keys.verify_embed_key(db, raw)).key_id == key.key_id
    assert raw not in res.text  # the key is only shown via the copy endpoint (F-10)


async def test_create_user_rag_stores_provider_model_only(db, user_client):
    res = await user_client.client.post(
        "/rags",
        json={"embedding_mode": "user", "provider": "openai", "model": "text-embedding-3-small"},
    )
    assert res.status_code == 201
    rag = await db.get(Rag, res.json()["rag_id"])
    assert (rag.embedding_provider, rag.embedding_model) == ("openai", "text-embedding-3-small")
    assert await _keys(db, rag.rag_id) == []


@pytest.mark.parametrize("field", ["api_key", "key", "EMBED_API_KEY"])
async def test_user_mode_with_key_field_is_400(db, user_client, field):
    body = {"embedding_mode": "user", "provider": "openai", "model": "m", field: "sk-secret"}
    res = await user_client.client.post("/rags", json=body)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "sk-secret" not in res.text  # never echo a key value back
    assert (await db.execute(select(Rag))).first() is None


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"embedding_mode": "bogus"},
        {"embedding_mode": "user"},  # provider/model required
        {"embedding_mode": "user", "provider": "", "model": "m"},
        {"embedding_mode": "obot", "provider": "openai"},
    ],
)
async def test_invalid_bodies_are_400(user_client, body):
    res = await user_client.client.post("/rags", json=body)
    assert res.status_code == 400


async def test_create_requires_session_and_csrf(client, db, user_client):
    c = user_client.client
    del c.headers["X-OBot-CSRF"]
    assert (await c.post("/rags", json={"embedding_mode": "obot"})).status_code == 403
    c.cookies.clear()
    assert (await c.post("/rags", json={"embedding_mode": "obot"})).status_code == 401


async def _create(c, **body) -> str:
    res = await c.post("/rags", json=body or {"embedding_mode": "obot"})
    assert res.status_code == 201
    return res.json()["rag_id"]


async def test_switch_obot_to_user_revokes_key(db, user_client):
    c = user_client.client
    rag_id = await _create(c)
    (old,) = await _keys(db, rag_id)
    raw = keys.decrypt(old)

    res = await c.put(
        f"/rags/{rag_id}/embedding",
        json={"embedding_mode": "user", "provider": "voyage", "model": "voyage-3"},
    )
    assert res.status_code == 200
    assert res.json() == {
        "embedding_mode": "user",
        "env_keys": ["EMBED_BASE_URL", "EMBED_API_KEY", "EMBED_MODEL"],
    }
    (old,) = await _keys(db, rag_id)
    assert old.revoked_at is not None
    assert await keys.verify_embed_key(db, raw) is None
    rag = await db.get(Rag, rag_id)
    assert (rag.embedding_mode, rag.embedding_provider, rag.embedding_model) == (
        "user",
        "voyage",
        "voyage-3",
    )


async def test_switch_user_to_obot_issues_key_and_clears_provider(db, user_client):
    c = user_client.client
    rag_id = await _create(c, embedding_mode="user", provider="openai", model="m")

    res = await c.put(f"/rags/{rag_id}/embedding", json={"embedding_mode": "obot"})
    assert res.status_code == 200
    assert res.json() == {"embedding_mode": "obot", "env_keys": ["OBOT_EMBED_KEY"]}
    (key,) = await _keys(db, rag_id)
    assert key.revoked_at is None
    rag = await db.get(Rag, rag_id)
    assert (rag.embedding_provider, rag.embedding_model) == (None, None)


async def test_obot_to_obot_keeps_the_same_key(db, user_client):
    c = user_client.client
    rag_id = await _create(c)
    res = await c.put(f"/rags/{rag_id}/embedding", json={"embedding_mode": "obot"})
    assert res.status_code == 200
    keys_now = await _keys(db, rag_id)
    assert len(keys_now) == 1 and keys_now[0].revoked_at is None


async def test_change_embedding_rejects_key_field(user_client):
    c = user_client.client
    rag_id = await _create(c)
    body = {"embedding_mode": "user", "provider": "p", "model": "m", "api_key": "sk-x"}
    res = await c.put(f"/rags/{rag_id}/embedding", json=body)
    assert res.status_code == 400


async def test_change_embedding_draft_only(db, user_client):
    c = user_client.client
    rag_id = await _create(c)
    rag = await db.get(Rag, rag_id)
    rag.status = "merged"
    await db.commit()
    res = await c.put(
        f"/rags/{rag_id}/embedding",
        json={"embedding_mode": "user", "provider": "p", "model": "m"},
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    # nothing changed: same mode, key still active
    rag = await db.get(Rag, rag_id)
    await db.refresh(rag)
    assert rag.embedding_mode == "obot"
    (key,) = await _keys(db, rag_id)
    assert key.revoked_at is None


async def test_change_embedding_other_users_rag_is_404(db, client, user_client):
    rag_id = await _create(user_client.client)
    other = await sign_in(db, client, await make_user(db, login="mallory"))
    res = await other.client.put(f"/rags/{rag_id}/embedding", json={"embedding_mode": "obot"})
    assert res.status_code == 404
    assert (
        await other.client.put("/rags/rag_nope/embedding", json={"embedding_mode": "obot"})
    ).status_code == 404


async def test_verify_embed_key_rejects_garbage(db):
    assert await keys.verify_embed_key(db, "sk-not-ours") is None
    assert await keys.verify_embed_key(db, "obk_live_unknown") is None


async def test_obot_user_obot_round_trip_issues_a_fresh_key(db, user_client):
    c = user_client.client
    rag_id = await _create(c)
    (first,) = await _keys(db, rag_id)
    user_body = {"embedding_mode": "user", "provider": "p", "model": "m"}
    assert (await c.put(f"/rags/{rag_id}/embedding", json=user_body)).status_code == 200
    assert (
        await c.put(f"/rags/{rag_id}/embedding", json={"embedding_mode": "obot"})
    ).status_code == 200

    rows = await _keys(db, rag_id)
    active = [k for k in rows if k.revoked_at is None]
    assert len(rows) == 2 and len(active) == 1
    assert active[0].key_id != first.key_id
    assert await keys.active_key(db, rag_id) is not None


async def test_db_allows_only_one_active_key_per_rag(db, user_client):
    from sqlalchemy.exc import IntegrityError

    rag_id = await _create(user_client.client)
    with pytest.raises(IntegrityError):
        await keys.issue_key(db, rag_id)  # a second active key without revoking
    await db.rollback()
    await keys.revoke_keys(db, rag_id)
    await keys.issue_key(db, rag_id)  # fine once the old one is revoked
    await db.commit()


async def test_db_rejects_inconsistent_active_marker(db, user_client):
    from sqlalchemy.exc import IntegrityError

    rag_id = await _create(user_client.client)
    (key,) = await _keys(db, rag_id)
    key.revoked_at = key.created_at  # revoked but still marked active
    with pytest.raises(IntegrityError):
        await db.flush()
