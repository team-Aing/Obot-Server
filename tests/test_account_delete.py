"""Account deletion (spec F-18, §7.3 #37)."""

import pytest
from sqlalchemy import func, select, text

from app import keys
from app.config import get_settings
from app.documents import storage
from app.models import ApiKey, Bot, Document, PullRequest, Rag, User, UserSession, new_id
from tests.conftest import make_user, sign_in

CONFIRM = {"confirm": "삭제"}


@pytest.fixture(autouse=True)
async def storage_and_cascades(db, tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    # SQLite cascades only when asked; the tests share one connection
    await db.execute(text("PRAGMA foreign_keys=ON"))
    await db.commit()


async def _own_everything(db, user, pr_status="merged") -> str:
    """A RAG with a document, a bot, a PR, a key and a stored file."""
    rag = Rag(rag_id=new_id("rag_"), user_id=user.user_id, name="shop", embedding_mode="obot")
    db.add(rag)
    await db.flush()
    bot = Bot(bot_id=new_id("bot_"), user_id=user.user_id, rag_id=rag.rag_id, name="b", slug="b")
    doc = Document(
        doc_id=new_id("doc_"), rag_id=rag.rag_id, name="d", slug="d", filename="d", format="json"
    )
    db.add_all([bot, doc])
    await db.flush()
    db.add(
        PullRequest(
            pr_id=new_id("pr_"),
            rag_id=rag.rag_id,
            bot_id=bot.bot_id,
            type="create",
            status=pr_status,
            branch="obot/shop",
            doc_ids=[],
            bot_ids=[],
        )
    )
    await keys.issue_key(db, rag.rag_id)
    await db.commit()
    storage.doc_dir(rag.rag_id, doc.doc_id).mkdir(parents=True, exist_ok=True)
    return rag.rag_id


async def _delete(client, body=CONFIRM):
    return await client.request("DELETE", "/users/me", json=body)


async def test_delete_removes_everything_of_this_user_only(db, client):
    alice, bob = await make_user(db), await make_user(db, login="bob")
    mine, theirs = await _own_everything(db, alice), await _own_everything(db, bob)
    await sign_in(db, client, alice)

    r = await _delete(client)

    assert r.status_code == 204
    assert r.headers["set-cookie"].startswith(f'{get_settings().session_cookie}=""')
    for model in (User, Rag, Document, Bot, PullRequest, ApiKey):
        assert await db.scalar(select(func.count()).select_from(model)) == 1, model
    assert await db.scalar(select(func.count()).select_from(UserSession)) == 0
    assert await db.scalar(select(Rag.rag_id)) == theirs
    assert not (get_settings().storage_dir / mine).exists()
    assert (get_settings().storage_dir / theirs).exists()


async def test_delete_while_a_pr_is_creating_is_409_and_keeps_everything(db, client):
    user = await make_user(db)
    rag_id = await _own_everything(db, user, pr_status="creating")
    await sign_in(db, client, user)

    assert (await _delete(client)).status_code == 409
    assert (await client.get("/users/me")).status_code == 200
    assert (get_settings().storage_dir / rag_id).exists()


async def test_delete_needs_confirm_csrf_and_login(user_client):
    c = user_client.client
    assert (await _delete(c, {"confirm": "yes"})).status_code == 400
    assert (await c.delete("/users/me")).status_code == 400
    del c.headers["X-OBot-CSRF"]
    assert (await _delete(c)).status_code == 403
    assert (await c.get("/users/me")).status_code == 200
    c.cookies.clear()
    assert (await _delete(c)).status_code == 401
