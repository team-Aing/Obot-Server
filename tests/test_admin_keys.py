"""F-20 admin keys: GET /admin/keys, POST /admin/keys/{key_id}/revoke."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from app import keys, moderation
from app.errors import ApiError
from app.models import ApiKey, Rag, User, new_id
from tests.conftest import make_user

T0 = datetime(2026, 12, 1, 9, 0, 0)
REVOKE = "/admin/keys/key_1/revoke"


async def _rag(db, owner: User, name: str | None = "상품 안내") -> Rag:
    rag = Rag(rag_id=new_id("rag_"), user_id=owner.user_id, name=name, embedding_mode="obot")
    db.add(rag)
    await db.flush()
    return rag


async def _key(db, rag: Rag, key_id: str, **fields) -> ApiKey:
    fields = {"kind": "embed", "prefix": "obk_live_ab12", "created_at": T0} | fields
    key = ApiKey(
        key_id=key_id,
        rag_id=rag.rag_id,
        key_hash=f"hash-{key_id}",
        key_encrypted="x",
        active_rag_id=None if fields.get("revoked_at") else rag.rag_id,
        **fields,
    )
    db.add(key)
    await db.commit()
    return key


async def _ids(client, **params) -> list[str]:
    res = await client.get("/admin/keys", params=params)
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == len(body["items"])
    return [item["key_id"] for item in body["items"]]


@pytest.fixture
def revoke_calls(monkeypatch) -> list[tuple]:
    calls = []

    async def record(_db, admin, key_id, reason) -> None:
        calls.append((admin.user_id, key_id, reason))

    monkeypatch.setattr(moderation, "revoke_key", record)
    return calls


@pytest.mark.parametrize(("method", "path"), [("GET", "/admin/keys"), ("POST", REVOKE)])
async def test_anonymous_unauthorized(client, revoke_calls, method, path):
    res = await client.request(method, path, json={"reason": "유출"})
    assert res.status_code == 401
    assert revoke_calls == []


@pytest.mark.parametrize(("method", "path"), [("GET", "/admin/keys"), ("POST", REVOKE)])
async def test_non_admin_forbidden(user_client, revoke_calls, method, path):
    res = await user_client.client.request(method, path, json={"reason": "유출"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    assert revoke_calls == []


async def test_list_returns_spec_fields_for_active_and_revoked_keys(db, admin_client):
    rag = await _rag(db, await make_user(db, login="lkw-k"))
    await _key(db, rag, "key_old", kind="embed", revoked_at=T0 + timedelta(hours=1))
    await _key(
        db,
        rag,
        "key_new",
        kind="llm",
        prefix="obk_llm_cd34",
        created_at=T0 + timedelta(hours=1),
        last_used_at=T0 + timedelta(hours=2),
    )

    res = await admin_client.client.get("/admin/keys")
    assert res.status_code == 200
    assert res.json() == {
        "items": [
            {
                "key_id": "key_new",
                "prefix": "obk_llm_cd34",
                "kind": "llm",
                "user": "lkw-k",
                "rag_name": "상품 안내",
                "created_at": "2026-12-01T10:00:00Z",
                "last_used_at": "2026-12-01T11:00:00Z",
                "revoked_at": None,
            },
            {
                "key_id": "key_old",
                "prefix": "obk_live_ab12",
                "kind": "embed",
                "user": "lkw-k",
                "rag_name": "상품 안내",
                "created_at": "2026-12-01T09:00:00Z",
                "last_used_at": None,
                "revoked_at": "2026-12-01T10:00:00Z",
            },
        ],
        "total": 2,
    }


async def test_user_without_login_and_unnamed_rag(db, admin_client):
    owner = User(user_id=new_id("u_"), name="신민기")
    db.add(owner)
    await db.flush()
    await _key(db, await _rag(db, owner, name=None), "key_1")

    item = (await admin_client.client.get("/admin/keys")).json()["items"][0]
    assert (item["user"], item["rag_name"]) == ("신민기", None)


async def test_kind_filter(db, admin_client):
    rag = await _rag(db, await make_user(db))
    await _key(db, rag, "key_e")
    await _key(db, rag, "key_l", kind="llm", prefix="obk_llm_cd34")

    c = admin_client.client
    assert await _ids(c) == ["key_e", "key_l"]
    assert await _ids(c, kind="all") == ["key_e", "key_l"]
    assert await _ids(c, kind="embed") == ["key_e"]
    assert await _ids(c, kind="llm") == ["key_l"]
    assert await _ids(c, kind="llm", q="obk_live") == []


async def test_unknown_kind_rejected(admin_client):
    res = await admin_client.client.get("/admin/keys", params={"kind": "gpt"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_search_by_prefix_user_and_rag_name(db, admin_client):
    kim = await make_user(db, login="kim-dev")
    kim.name = "김철수"
    lee = await make_user(db, login="lee")
    await _key(db, await _rag(db, kim, "할인 50% 안내"), "key_1", prefix="obk_live_ab12")
    await _key(db, await _rag(db, lee, "faq_v2"), "key_2", prefix="obk_live_zz99")
    await _key(db, await _rag(db, lee, "faq-v2 50"), "key_3", prefix="obk_live_yy88")

    c = admin_client.client
    assert await _ids(c, q="live_ab1") == ["key_1"]
    assert await _ids(c, q="kim-d") == ["key_1"]
    assert await _ids(c, q="철수") == ["key_1"]
    assert await _ids(c, q="faq") == ["key_2", "key_3"]
    assert await _ids(c, q="50%") == ["key_1"]
    assert await _ids(c, q="q_v") == ["key_2"]
    assert await _ids(c, q="없는 이름") == []


async def test_paging_newest_first_with_stable_ties(db, admin_client):
    owner = await make_user(db)
    for key_id, hours in (("key_c", 0), ("key_b", 0), ("key_a", 0), ("key_z", 1)):
        await _key(
            db, await _rag(db, owner, key_id), key_id, created_at=T0 + timedelta(hours=hours)
        )

    pages = []
    for offset in (0, 2, 4):
        params = {"limit": 2, "offset": offset}
        body = (await admin_client.client.get("/admin/keys", params=params)).json()
        assert body["total"] == 4
        pages.append([item["key_id"] for item in body["items"]])
    assert pages == [["key_z", "key_a"], ["key_b", "key_c"], []]


async def test_list_never_exposes_or_reads_key_material(db, sessionmaker, admin_client):
    rag = await _rag(db, await make_user(db))
    issued = [await keys.issue_key(db, rag.rag_id, kind) for kind in ("embed", "llm")]
    await db.commit()

    statements = []
    engine = sessionmaker.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    res = await admin_client.client.get("/admin/keys")

    assert res.json()["total"] == 2
    key_queries = [s for s in statements if "api_keys" in s]
    assert key_queries
    assert not any("key_hash" in s or "key_encrypted" in s for s in key_queries)
    async with sessionmaker() as fresh:
        for key, raw in issued:
            assert key.prefix in res.text
            for secret in (raw, key.key_hash, key.key_encrypted):
                assert secret not in res.text
            verified = await keys.verify_key(fresh, raw, key.kind)
            assert verified is not None
            assert verified.key_id == key.key_id


async def test_revoke_passes_trimmed_reason_to_moderation(admin_client, revoke_calls):
    res = await admin_client.client.post(REVOKE, json={"reason": "  키 유출  "})
    assert res.status_code == 204
    assert res.content == b""
    assert revoke_calls == [(admin_client.user.user_id, "key_1", "키 유출")]


@pytest.mark.parametrize("token", [None, "wrong"])
async def test_revoke_needs_csrf(admin_client, revoke_calls, token):
    del admin_client.client.headers["X-OBot-CSRF"]
    headers = {"X-OBot-CSRF": token} if token else {}
    res = await admin_client.client.post(REVOKE, json={"reason": "유출"}, headers=headers)
    assert res.status_code == 403
    assert revoke_calls == []


@pytest.mark.parametrize("body", [{}, {"reason": ""}, {"reason": "   "}, {"reason": "a" * 256}])
async def test_revoke_rejects_bad_reason(admin_client, revoke_calls, body):
    res = await admin_client.client.post(REVOKE, json=body)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert revoke_calls == []


@pytest.mark.parametrize(("status", "code"), [(404, "NOT_FOUND"), (409, "CONFLICT")])
async def test_revoke_returns_moderation_error_unchanged(admin_client, monkeypatch, status, code):
    async def fail(*_args) -> None:
        raise ApiError(status, code, "처리할 수 없어요")

    monkeypatch.setattr(moderation, "revoke_key", fail)
    res = await admin_client.client.post(REVOKE, json={"reason": "유출"})
    assert res.status_code == status
    assert res.json() == {"error": {"code": code, "message": "처리할 수 없어요"}}
