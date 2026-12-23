"""F-20 admin bots and RAGs (#50-52): list, search, delete."""

from datetime import datetime, timedelta

import pytest

from app import moderation
from app.errors import ApiError
from app.models import Bot, Document, Rag, User, new_id
from tests.conftest import make_user

T0 = datetime(2026, 12, 1, 9, 0, 0)
DELETES = [("/admin/bots/bot_1", "admin_delete_bot"), ("/admin/rags/rag_1", "admin_delete_rag")]


async def _rag(db, owner: User, rag_id: str, name: str | None, *, minute: int = 0, docs: int = 0):
    at = T0 + timedelta(minutes=minute)
    db.add(
        Rag(rag_id=rag_id, user_id=owner.user_id, name=name, embedding_mode="obot", created_at=at)
    )
    await db.flush()
    for i in range(docs):
        db.add(
            Document(
                doc_id=new_id("doc_"),
                rag_id=rag_id,
                name=f"secret-doc-{i}",
                slug=f"d{i}",
                filename=f"d{i}.csv",
                format="csv",
            )
        )
    await db.commit()


async def _bot(db, owner: User, rag_id: str, bot_id: str, name: str, *, minute: int = 0):
    db.add(
        Bot(
            bot_id=bot_id,
            user_id=owner.user_id,
            rag_id=rag_id,
            name=name,
            slug=bot_id,
            system_prompt="secret-prompt",
            status="merged",
            created_at=T0 + timedelta(minutes=minute),
        )
    )
    await db.commit()


async def _list(signed, **params) -> dict:
    res = await signed.client.get("/admin/contents", params=params)
    assert res.status_code == 200
    return res.json()


def _ids(body: dict) -> list[str]:
    return [i["id"] for i in body["items"]]


@pytest.fixture
def moderation_calls(monkeypatch) -> list[tuple]:
    calls = []

    def recorder(name):
        async def record(_db, admin, target_id):
            calls.append((name, admin.user_id, target_id))

        return record

    for _, name in DELETES:
        monkeypatch.setattr(moderation, name, recorder(name))
    return calls


ENDPOINTS = [("GET", "/admin/contents"), *(("DELETE", path) for path, _ in DELETES)]


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
async def test_anonymous_unauthorized(client, moderation_calls, method, path):
    assert (await client.request(method, path)).status_code == 401
    assert moderation_calls == []


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
async def test_non_admin_forbidden(user_client, moderation_calls, method, path):
    res = await user_client.client.request(method, path)
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    assert moderation_calls == []


@pytest.mark.parametrize("token", [None, "wrong"])
@pytest.mark.parametrize(("path", "_name"), DELETES)
async def test_delete_needs_csrf(admin_client, moderation_calls, path, _name, token):
    del admin_client.client.headers["X-OBot-CSRF"]
    headers = {"X-OBot-CSRF": token} if token else {}
    res = await admin_client.client.delete(path, headers=headers)
    assert res.status_code == 403
    assert moderation_calls == []


@pytest.mark.parametrize(("path", "name"), DELETES)
async def test_delete_calls_moderation(admin_client, moderation_calls, path, name):
    res = await admin_client.client.delete(path)
    assert res.status_code == 204
    assert res.content == b""
    assert moderation_calls == [(name, admin_client.user.user_id, path.rsplit("/", 1)[1])]


@pytest.mark.parametrize(("path", "name"), DELETES)
async def test_delete_passes_moderation_errors_on(admin_client, monkeypatch, path, name):
    async def refuse(*_args):
        raise ApiError(409, "CONFLICT", "PR을 만드는 중이에요")

    monkeypatch.setattr(moderation, name, refuse)
    res = await admin_client.client.delete(path)
    assert res.status_code == 409
    assert res.json() == {"error": {"code": "CONFLICT", "message": "PR을 만드는 중이에요"}}


async def test_items_have_exactly_the_spec_fields(db, admin_client):
    owner = await make_user(db, login="lkw-k")
    await _rag(db, owner, "rag_1", "상품 안내", docs=3)
    await _bot(db, owner, "rag_1", "bot_1", "쇼핑 도우미", minute=1)

    shared = {"user": "lkw-k", "rag_name": "상품 안내", "document_count": 3, "bot_count": 1}
    # equality also proves that no prompt or document content is returned
    assert await _list(admin_client) == {
        "items": [
            {
                "type": "bot",
                "id": "bot_1",
                "name": "쇼핑 도우미",
                **shared,
                "status": "merged",
                "deletes_data": True,
                "created_at": "2026-12-01T09:01:00Z",
            },
            {
                "type": "rag",
                "id": "rag_1",
                "name": "상품 안내",
                **shared,
                "status": "draft",
                "deletes_data": False,
                "created_at": "2026-12-01T09:00:00Z",
            },
        ],
        "total": 2,
    }


async def test_empty_list(admin_client):
    assert await _list(admin_client) == {"items": [], "total": 0}


async def test_type_filter(db, admin_client):
    owner = await make_user(db)
    await _rag(db, owner, "rag_1", "r")
    await _bot(db, owner, "rag_1", "bot_1", "b", minute=1)

    for params, ids in [
        ({}, ["bot_1", "rag_1"]),
        ({"type": "all"}, ["bot_1", "rag_1"]),
        ({"type": "bot"}, ["bot_1"]),
        ({"type": "rag"}, ["rag_1"]),
    ]:
        body = await _list(admin_client, **params)
        assert (_ids(body), body["total"]) == (ids, len(ids))


async def test_unknown_type_is_rejected(admin_client):
    res = await admin_client.client.get("/admin/contents", params={"type": "document"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_search_matches_own_name_literally(db, admin_client):
    owner = await make_user(db)
    await _rag(db, owner, "rag_1", "100% FAQ")
    await _bot(db, owner, "rag_1", "bot_1", "shop_bot", minute=1)
    await _bot(db, owner, "rag_1", "bot_2", "shopbot", minute=2)

    for q, ids in [
        ("shop", ["bot_2", "bot_1"]),
        ("FAQ", ["bot_2", "bot_1", "rag_1"]),  # a RAG's name also finds its bots
        ("%", ["bot_2", "bot_1", "rag_1"]),
        ("_", ["bot_1"]),
        ("none", []),
    ]:
        body = await _list(admin_client, q=q)
        assert (_ids(body), body["total"]) == (ids, len(ids)), q
    assert _ids(await _list(admin_client, q="shop", type="rag")) == []


async def test_search_by_owner_login_or_name(db, admin_client):
    owner = await make_user(db, login="lkw-k")
    owner.name = "이건우"
    no_login = User(user_id=new_id("u_"), name="신민기")
    db.add(no_login)
    await db.flush()
    await _rag(db, owner, "rag_1", "r1")
    await _bot(db, owner, "rag_1", "bot_1", "b1", minute=1)
    await _rag(db, no_login, "rag_2", None, minute=2)

    assert _ids(await _list(admin_client, q="lkw")) == ["bot_1", "rag_1"]
    assert _ids(await _list(admin_client, q="건우")) == ["bot_1", "rag_1"]
    body = await _list(admin_client, q="민기")
    assert _ids(body) == ["rag_2"]
    assert body["items"][0]["user"] == "신민기"


async def test_pages_cross_the_bot_and_rag_mix(db, admin_client):
    owner = await make_user(db)
    await _rag(db, owner, "rag_1", "r1", minute=1)
    await _bot(db, owner, "rag_1", "bot_2", "b2", minute=2)
    await _rag(db, owner, "rag_3", "r3", minute=3)
    # same time: the id decides
    await _rag(db, owner, "rag_4", "r4", minute=4)
    await _bot(db, owner, "rag_3", "bot_5", "b5", minute=4)
    await _bot(db, owner, "rag_3", "bot_4", "b4", minute=4)

    order = ["bot_4", "bot_5", "rag_4", "rag_3", "bot_2", "rag_1"]
    assert _ids(await _list(admin_client)) == order
    for offset in (0, 2, 4, 6):
        body = await _list(admin_client, limit=2, offset=offset)
        assert (_ids(body), body["total"]) == (order[offset : offset + 2], 6)


async def test_counts_and_deletes_data(db, admin_client):
    owner = await make_user(db)
    await _rag(db, owner, "rag_1", "r1", docs=3)
    await _bot(db, owner, "rag_1", "bot_1", "b1")
    await _bot(db, owner, "rag_1", "bot_2", "b2")
    await _rag(db, owner, "rag_2", "r2", docs=1)
    await _bot(db, owner, "rag_2", "bot_3", "b3")

    items = (await _list(admin_client))["items"]
    assert {i["id"]: (i["document_count"], i["bot_count"], i["deletes_data"]) for i in items} == {
        "bot_1": (3, 2, False),
        "bot_2": (3, 2, False),
        "rag_1": (3, 2, False),
        "bot_3": (1, 1, True),
        "rag_2": (1, 1, False),
    }


async def test_unnamed_draft_is_listed(db, admin_client):
    owner = await make_user(db)
    await _rag(db, owner, "rag_1", None)

    (item,) = (await _list(admin_client))["items"]
    assert (item["name"], item["rag_name"], item["status"]) == (None, None, "draft")
    assert (item["document_count"], item["bot_count"], item["deletes_data"]) == (0, 0, False)
