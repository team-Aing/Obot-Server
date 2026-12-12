"""F-07 POST /rags/{id}/pull-requests: validation, branch choice, slug renames (§5.2, §5.3)."""

import pytest
from sqlalchemy import select

from app.models import PullRequest, Rag, new_id, utcnow
from app.pipeline import job
from tests.conftest import make_user, sign_in
from tests.pipeline_fixtures import PIPELINE, REPO, add_bot, add_doc, make_rag

pytestmark = PIPELINE


@pytest.fixture(autouse=True)
def no_job(monkeypatch, deps):
    async def noop(*_args):
        return None

    monkeypatch.setattr(job, "run_pr_job", noop)


def _post(c, rag_id, **body):
    return c.post(f"/rags/{rag_id}/pull-requests", json={"type": "create"} | body)


async def _pr(db, rag, status, branch="obot/sangpum-annae", number=None, **kw) -> PullRequest:
    pr = PullRequest(
        pr_id=new_id("pr_"),
        rag_id=rag.rag_id,
        type="create",
        status=status,
        branch=branch,
        number=number,
        created_at=utcnow(),
        **kw,
    )
    db.add(pr)
    await db.commit()
    return pr


async def test_create_returns_202_and_creating_row(db, user_client, gh):
    rag = await make_rag(db, user_client.user)
    await add_doc(db, rag, "products")
    res = await _post(user_client.client, rag.rag_id)
    assert res.status_code == 202, res.text
    body = res.json()
    assert body | {"pr_id": None} == {
        "pr_id": None,
        "status": "creating",
        "branch": "obot/sangpum-annae",
        "slug_renames": [],
    }
    pr = await db.get(PullRequest, body["pr_id"])
    assert pr.status == "creating" and pr.type == "create"
    assert pr.progress == {"step": "organize_documents", "done": 0, "total": 4}


async def _merged_rag(db, user):
    rag = await make_rag(db, user, status="merged")
    await _pr(db, rag, "merged", number=1)
    return rag


@pytest.mark.parametrize(
    "case",
    [
        "no_docs",
        "no_target",
        "processing",
        "error",
        "public",
        "bot_early",
        "nothing",
        "create_late",
    ],
)
async def test_400_cases(db, user_client, gh, case):
    user = user_client.user
    body = {}
    if case == "no_target":
        rag = await make_rag(db, user, target=False)
        await add_doc(db, rag, "products")
    elif case in ("nothing", "create_late"):
        rag = await _merged_rag(db, user)
        await add_doc(db, rag, "products", shipped=True)
        body = {"type": "update"} if case == "nothing" else {}
    elif case == "bot_early":
        rag = await make_rag(db, user)
        doc = await add_doc(db, rag, "products")
        bot = await add_bot(db, rag, "shop", [doc.doc_id])
        body = {"type": "bot", "bot_id": bot.bot_id}
    else:
        rag = await make_rag(db, user)
        if case in ("processing", "error"):
            await add_doc(db, rag, "products", status=case)
        elif case == "public":
            gh.add(REPO, id=101, private=False)
            await add_doc(db, rag, "products")
    res = await _post(user_client.client, rag.rag_id, **body)
    assert res.status_code == 400, res.text
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_public_repo_with_confirm_is_ok(db, user_client, gh):
    gh.add(REPO, id=101, private=False)
    rag = await make_rag(db, user_client.user)
    await add_doc(db, rag, "products")
    res = await _post(user_client.client, rag.rag_id, confirm_public=True)
    assert res.status_code == 202


async def test_409_while_creating(db, user_client, gh):
    rag = await make_rag(db, user_client.user)
    await add_doc(db, rag, "products")
    await _pr(db, rag, "creating")
    res = await _post(user_client.client, rag.rag_id)
    assert res.status_code == 409 and res.json()["error"]["code"] == "CONFLICT"


async def test_branch_exists_409_with_suggestion(db, user_client, gh):
    gh.branches[REPO].add("obot/sangpum-annae")
    rag = await make_rag(db, user_client.user)
    await add_doc(db, rag, "products")
    res = await _post(user_client.client, rag.rag_id)
    assert res.status_code == 409
    err = res.json()["error"]
    assert err["code"] == "BRANCH_EXISTS" and err["suggested_branch"] == "obot/sangpum-annae-2"

    res = await _post(user_client.client, rag.rag_id, head_branch="obot/sangpum-annae-2")
    assert res.status_code == 202 and res.json()["branch"] == "obot/sangpum-annae-2"
    await db.refresh(rag)
    assert rag.target["head_branch"] == "obot/sangpum-annae-2"


@pytest.mark.parametrize("branch", ["main", "feature/x", "obot/../x"])
async def test_head_branch_must_be_obot(db, user_client, gh, branch):
    rag = await make_rag(db, user_client.user)
    res = await _post(user_client.client, rag.rag_id, head_branch=branch)
    assert res.status_code == 400


async def test_failed_row_branch_is_reused(db, user_client, gh):
    gh.branches[REPO].add("obot/sangpum-annae")
    rag = await make_rag(db, user_client.user, status="failed")
    await add_doc(db, rag, "products")
    await _pr(db, rag, "failed")
    res = await _post(user_client.client, rag.rag_id)
    assert res.status_code == 202 and res.json()["branch"] == "obot/sangpum-annae"


async def test_after_merge_auto_suffixes_branch(db, user_client, gh):
    rag = await _merged_rag(db, user_client.user)
    await add_doc(db, rag, "products", shipped=True)
    await add_doc(db, rag, "faq")
    res = await _post(user_client.client, rag.rag_id, type="update")
    assert res.status_code == 202 and res.json()["branch"] == "obot/sangpum-annae-2"


async def test_update_on_open_pr_reuses_row(db, user_client, gh):
    rag = await make_rag(db, user_client.user, status="pr_open")
    await add_doc(db, rag, "products", shipped=True)
    await add_doc(db, rag, "faq")
    pr = await _pr(db, rag, "open", number=3)
    res = await _post(user_client.client, rag.rag_id, type="update")
    assert res.status_code == 202 and res.json()["pr_id"] == pr.pr_id
    await db.refresh(pr)
    assert (pr.status, pr.type, pr.number) == ("creating", "update", 3)


async def test_update_with_deleted_slug_only_is_pending(db, user_client, gh):
    rag = await _merged_rag(db, user_client.user)
    await add_doc(db, rag, "products", shipped=True)
    rag.deleted_slugs = ["faq"]
    await db.commit()
    res = await _post(user_client.client, rag.rag_id, type="update")
    assert res.status_code == 202


async def test_new_doc_slug_conflict_renamed_after_merge(db, user_client, gh):
    gh.dirs[(REPO, "obot_rag/data")] = ["products", "faq"]
    rag = await _merged_rag(db, user_client.user)
    shipped = await add_doc(db, rag, "products", shipped=True)
    new = await add_doc(db, rag, "faq")
    res = await _post(user_client.client, rag.rag_id, type="update")
    assert res.status_code == 202, res.text
    assert res.json()["slug_renames"] == [{"doc_id": new.doc_id, "from": "faq", "to": "faq-2"}]
    await db.refresh(shipped)
    assert shipped.slug == "products"


async def test_bot_invalid_lists_bots(db, user_client, gh):
    rag = await make_rag(db, user_client.user)
    await add_doc(db, rag, "products")
    bot = await add_bot(db, rag, "shop", [])
    res = await _post(user_client.client, rag.rag_id)
    assert res.status_code == 400
    err = res.json()["error"]
    assert err["code"] == "BOT_INVALID" and err["bots"] == [
        {"bot_id": bot.bot_id, "name": bot.name}
    ]


async def test_null_tone_language_accepted(db, user_client, gh):
    rag = await make_rag(db, user_client.user)
    doc = await add_doc(db, rag, "products")
    bot = await add_bot(db, rag, "shop", [doc.doc_id], tone=None, language=None)
    assert (await _post(user_client.client, rag.rag_id)).status_code == 202
    await db.refresh(bot)
    assert (bot.tone, bot.language) == (None, None)  # defaults apply when rendering only


async def test_create_after_closed_pr_gets_fresh_branch(db, user_client, gh):
    gh.branches[REPO].add("obot/sangpum-annae")
    rag = await make_rag(db, user_client.user)
    await add_doc(db, rag, "products", shipped=True)
    await _pr(db, rag, "closed")
    res = await _post(user_client.client, rag.rag_id)
    assert res.status_code == 202 and res.json()["branch"] == "obot/sangpum-annae-2"


async def test_explicit_branch_of_closed_pr_is_409(db, user_client, gh):
    rag = await make_rag(db, user_client.user)
    await add_doc(db, rag, "products")
    await _pr(db, rag, "closed", branch="obot/old")
    res = await _post(user_client.client, rag.rag_id, head_branch="obot/old")
    assert res.status_code == 409 and res.json()["error"]["code"] == "BRANCH_EXISTS"


async def test_bot_pr_needs_shipped_documents(db, user_client, gh):
    rag = await _merged_rag(db, user_client.user)
    doc = await add_doc(db, rag, "faq")
    bot = await add_bot(db, rag, "shop", [doc.doc_id])
    res = await _post(user_client.client, rag.rag_id, type="bot", bot_id=bot.bot_id)
    assert res.status_code == 400 and res.json()["error"]["code"] == "BOT_INVALID"


async def test_bot_pr_ok(db, user_client, gh):
    rag = await _merged_rag(db, user_client.user)
    doc = await add_doc(db, rag, "products", shipped=True)
    bot = await add_bot(db, rag, "shop", [doc.doc_id])
    res = await _post(user_client.client, rag.rag_id, type="bot", bot_id=bot.bot_id)
    assert res.status_code == 202
    pr = await db.get(PullRequest, res.json()["pr_id"])
    assert pr.progress["step"] == "commit_branch" and pr.bot_id == bot.bot_id


async def test_embed_unavailable_503(db, user_client, gh, monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("OBOT_EMBED_SERVER_URL", "")
    get_settings.cache_clear()
    obot = await make_rag(db, user_client.user, mode="obot")
    await add_doc(db, obot, "products")
    res = await _post(user_client.client, obot.rag_id)
    assert res.status_code == 503 and res.json()["error"]["code"] == "EMBED_UNAVAILABLE"


async def test_no_push_permission_403(db, user_client, gh):
    gh.add(REPO, id=101, can_push=False)
    rag = await make_rag(db, user_client.user)
    await add_doc(db, rag, "products")
    assert (await _post(user_client.client, rag.rag_id)).status_code == 403


async def test_other_users_rag_404(db, client, gh):
    owner = await make_user(db, login="owner")
    rag = await make_rag(db, owner)
    await add_doc(db, rag, "products")
    other = await sign_in(db, client, await make_user(db, login="other"))
    assert (await _post(other.client, rag.rag_id)).status_code == 404
    assert not (await db.execute(select(PullRequest))).scalars().all()


async def test_requires_csrf(db, user_client, gh):
    rag = await make_rag(db, user_client.user)
    del user_client.client.headers["X-OBot-CSRF"]
    assert (await _post(user_client.client, rag.rag_id)).status_code in (401, 403)


async def test_bad_body_shape_400(db, user_client, gh):
    rag = await make_rag(db, user_client.user)
    res = await user_client.client.post(f"/rags/{rag.rag_id}/pull-requests", json={"type": "bot"})
    assert res.status_code == 400


async def test_target_changed_during_github_calls_is_409(db, sessionmaker, user_client, gh):
    rag = await make_rag(db, user_client.user)
    await add_doc(db, rag, "products")
    rag_id = rag.rag_id

    async def switch_target(full_name):
        async with sessionmaker() as other:
            r = await other.get(Rag, rag_id)
            r.target = {**r.target, "repo": "acme/other"}
            await other.commit()
        return ["main"]

    gh.list_branches = switch_target
    res = await _post(user_client.client, rag_id)
    assert res.status_code == 409 and res.json()["error"]["code"] == "CONFLICT"


@pytest.mark.parametrize("action", ["target", "embedding", "delete"])
async def test_rag_writes_blocked_while_creating(db, user_client, gh, action):
    rag = await make_rag(db, user_client.user)
    rid = rag.rag_id
    await _pr(db, rag, "creating")
    c = user_client.client
    if action == "target":
        res = await c.put(f"/rags/{rid}/target", json={"repo": REPO, "base_branch": "main"})
    elif action == "embedding":
        res = await c.put(f"/rags/{rid}/embedding", json={"embedding_mode": "obot"})
    else:
        res = await c.delete(f"/rags/{rid}")
    assert res.status_code == 409, res.text
