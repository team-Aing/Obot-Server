"""F-20 end to end: the admin endpoints with the real `app.moderation`, nothing mocked."""

import httpx
import pytest
from sqlalchemy import select

from app import keys
from app.documents import storage
from app.models import AdminAction, ApiKey, Bot, PullRequest, Rag, new_id
from tests.conftest import SignedIn, make_user, sign_in
from tests.pipeline_fixtures import PIPELINE, add_doc, make_rag

pytestmark = PIPELINE


@pytest.fixture
async def owner(app, db) -> SignedIn:
    """A signed-in user with their own client, next to `admin_client`."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield await sign_in(db, c, await make_user(db, login="lkw-k"))


@pytest.fixture
async def rag(db, owner) -> Rag:
    return await make_rag(db, owner.user, mode="obot", status="merged")


async def _bot(db, rag, slug) -> str:
    bot_id = new_id("bot_")
    bot = Bot(bot_id=bot_id, user_id=rag.user_id, rag_id=rag.rag_id, name=slug, slug=slug)
    db.add(bot)
    await db.commit()
    return bot_id


async def _actions(sessionmaker) -> list[tuple]:
    async with sessionmaker() as fresh:
        rows = (await fresh.execute(select(AdminAction))).scalars().all()
    return [
        (a.admin_login, a.action, a.target_type, a.target_id, a.target_label, a.reason)
        for a in rows
    ]


async def _works(sessionmaker, raw: str, kind: str) -> bool:
    async with sessionmaker() as fresh:
        return await keys.verify_key(fresh, raw, kind) is not None


async def test_suspend_blocks_and_unsuspend_restores_the_same_keys(
    db, sessionmaker, admin_client, owner, rag
):
    raws = [((await keys.issue_key(db, rag.rag_id, kind))[1], kind) for kind in ("embed", "llm")]
    await db.commit()
    uid = owner.user.user_id
    admin = admin_client.client

    res = await admin.post(f"/admin/users/{uid}/suspend", json={"reason": "  스팸 발송 \n"})
    assert res.status_code == 204
    res = await owner.client.get("/users/me")
    assert res.status_code == 403
    assert res.json() == {"error": {"code": "ACCOUNT_SUSPENDED", "message": "스팸 발송"}}
    assert [await _works(sessionmaker, *r) for r in raws] == [False, False]
    (item,) = (await admin.get("/admin/users?status=suspended")).json()["items"]
    assert (item["user_id"], item["suspended_reason"]) == (uid, "스팸 발송")
    again = await admin.post(f"/admin/users/{uid}/suspend", json={"reason": "x"})
    assert again.status_code == 409

    assert (await admin.post(f"/admin/users/{uid}/unsuspend")).status_code == 204
    assert (await owner.client.get("/users/me")).status_code == 200
    assert [await _works(sessionmaker, *r) for r in raws] == [True, True]
    assert (await admin.post(f"/admin/users/{uid}/unsuspend")).status_code == 409
    assert sorted(await _actions(sessionmaker), key=lambda a: a[1]) == [
        ("root", "suspend", "user", uid, "lkw-k", "스팸 발송"),
        ("root", "unsuspend", "user", uid, "lkw-k", None),
    ]


async def test_admin_cannot_be_suspended(sessionmaker, admin_client):
    path = f"/admin/users/{admin_client.user.user_id}/suspend"
    assert (await admin_client.client.post(path, json={"reason": "x"})).status_code == 409
    assert (await admin_client.client.get("/users/me")).status_code == 200
    assert await _actions(sessionmaker) == []


async def test_revoke_stops_only_that_key_and_the_user_can_issue_a_new_one(
    db, sessionmaker, admin_client, owner, rag
):
    embed, embed_raw = await keys.issue_key(db, rag.rag_id, "embed")
    _, llm_raw = await keys.issue_key(db, rag.rag_id, "llm")
    key_id, prefix = embed.key_id, embed.prefix
    await db.commit()
    path = f"/admin/keys/{key_id}/revoke"

    res = await admin_client.client.post(path, json={"reason": "  유출 \n"})
    assert res.status_code == 204
    assert not await _works(sessionmaker, embed_raw, "embed")
    assert await _works(sessionmaker, llm_raw, "llm")
    assert (await admin_client.client.post(path, json={"reason": "유출"})).status_code == 409

    res = await owner.client.post(f"/rags/{rag.rag_id}/api-key/rotate")
    assert res.status_code == 200
    assert await _works(sessionmaker, res.json()["key"], "embed")
    assert await _actions(sessionmaker) == [("root", "revoke_key", "key", key_id, prefix, "유출")]


async def test_deleting_the_last_bot_needs_with_data_and_takes_the_rag(
    db, sessionmaker, admin_client, rag
):
    rag_id = rag.rag_id
    await add_doc(db, rag, "a")
    first, last = await _bot(db, rag, "one"), await _bot(db, rag, "two")
    folder = storage.doc_dir(rag_id, "x").parent
    c = admin_client.client

    async def exists(model, id_) -> bool:
        async with sessionmaker() as fresh:
            return await fresh.get(model, id_) is not None

    assert (await c.delete(f"/admin/bots/{first}")).status_code == 204
    assert await exists(Rag, rag_id) and folder.exists()
    only_first = [("root", "delete_bot", "bot", first, "one", None)]
    assert await _actions(sessionmaker) == only_first

    # a page loaded before the first delete still shows deletes_data=false for this one
    res = await c.delete(f"/admin/bots/{last}")
    assert (res.status_code, res.json()["error"]["code"]) == (409, "CONFLICT")
    assert await exists(Rag, rag_id) and await exists(Bot, last) and folder.exists()
    assert await _actions(sessionmaker) == only_first

    assert (await c.delete(f"/admin/bots/{last}?with_data=true")).status_code == 204
    assert not await exists(Rag, rag_id) and not folder.exists()
    assert sorted(await _actions(sessionmaker)) == sorted(
        [
            *only_first,
            ("root", "delete_bot", "bot", last, "two", None),
            ("root", "delete_rag", "rag", rag_id, "상품 안내", None),
        ]
    )


async def test_with_data_on_a_bot_that_is_not_the_last_keeps_the_rag(
    db, sessionmaker, admin_client, rag
):
    await add_doc(db, rag, "a")
    first, other = await _bot(db, rag, "one"), await _bot(db, rag, "two")
    res = await admin_client.client.delete(f"/admin/bots/{first}?with_data=true")
    assert res.status_code == 204
    async with sessionmaker() as fresh:
        assert await fresh.get(Rag, rag.rag_id) and await fresh.get(Bot, other)
    assert storage.doc_dir(rag.rag_id, "x").parent.exists()
    assert await _actions(sessionmaker) == [("root", "delete_bot", "bot", first, "one", None)]


async def test_shipped_rag_with_bots_can_be_deleted_but_not_during_a_pr_job(
    db, sessionmaker, admin_client, rag
):
    rag_id, bot_id = rag.rag_id, await _bot(db, rag, "one")
    pr = PullRequest(
        pr_id=new_id("pr_"), rag_id=rag_id, type="create", status="creating", branch="obot/x"
    )
    db.add(pr)
    await db.commit()
    for path in (f"/admin/rags/{rag_id}", f"/admin/bots/{bot_id}?with_data=true"):
        assert (await admin_client.client.delete(path)).status_code == 409
    assert await _actions(sessionmaker) == []

    pr.status = "merged"
    await db.commit()
    assert (await admin_client.client.delete(f"/admin/rags/{rag_id}")).status_code == 204
    assert await _actions(sessionmaker) == [
        ("root", "delete_rag", "rag", rag_id, "상품 안내", None)
    ]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/admin/users/nope/suspend"),
        ("POST", "/admin/users/nope/unsuspend"),
        ("POST", "/admin/keys/nope/revoke"),
        ("DELETE", "/admin/bots/nope"),
        ("DELETE", "/admin/rags/nope"),
    ],
)
async def test_missing_target_is_404(sessionmaker, admin_client, method, path):
    res = await admin_client.client.request(method, path, json={"reason": "x"})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")
    assert await _actions(sessionmaker) == []


async def test_rejected_upload_shows_up_in_the_failure_list(admin_client, owner, rag):
    files = [("files", ("bad.jsonl", b"{bad\n"))]
    res = await owner.client.post(f"/rags/{rag.rag_id}/documents", files=files)
    assert res.status_code == 200
    (item,) = (await admin_client.client.get("/admin/failures")).json()["items"]
    assert (item["kind"], item["user"], item["target"], item["code"], item["message"]) == (
        "upload",
        "lkw-k",
        "bad.jsonl",
        "INVALID_FILE",
        "1번째 줄이 올바른 JSON이 아니에요",
    )


async def test_key_use_is_shown(db, admin_client, rag):
    from app.routers.metered import record_usage

    key, _ = await keys.issue_key(db, rag.rag_id)
    await db.commit()
    await record_usage(db, await db.get(ApiKey, key.key_id), 5)
    (item,) = (await admin_client.client.get("/admin/keys")).json()["items"]
    assert item["last_used_at"] is not None
