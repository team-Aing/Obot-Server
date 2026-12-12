"""§8.4 PR job: steps, caching, bookkeeping, failures, and the startup sweep."""

import pytest
from sqlalchemy import select

from app.models import Bot, Document, PullRequest, Rag, new_id
from app.pipeline import job
from app.pipeline.claude_fill import LlmError
from tests.pipeline_fixtures import PIPELINE, FakeDeps, add_bot, add_doc, make_rag

pytestmark = PIPELINE


async def _creating(db, rag, pr_type="create", **kw) -> PullRequest:
    fields = {"files": [], "doc_ids": [], "bot_ids": []} | kw
    pr = PullRequest(
        pr_id=new_id("pr_"),
        rag_id=rag.rag_id,
        type=pr_type,
        status="creating",
        branch="obot/sangpum-annae",
        progress={"step": "organize_documents", "done": 0, "total": 4},
        **fields,
    )
    db.add(pr)
    await db.commit()
    return pr


async def _run(sessionmaker, db, pr, fake):
    pr_id = pr.pr_id
    await job.run_pr_job(sessionmaker, pr_id, fake.as_job_deps())
    db.expire_all()
    return await db.get(PullRequest, pr_id)


async def test_create_happy_path_user_mode(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user)
    rag_id = rag.rag_id
    doc = await add_doc(db, rag, "products")
    doc_id = doc.doc_id
    bot = await add_bot(db, rag, "shop", [doc_id])
    bot_id = bot.bot_id
    fake = FakeDeps()
    pr = await _run(sessionmaker, db, await _creating(db, rag), fake)

    assert (pr.status, pr.number, pr.error) == ("open", 1, None)
    assert pr.url == "https://github.com/acme/shop-api/pull/1" and pr.mergeable is True
    assert pr.progress == {"step": "open_pr", "done": 4, "total": 4}
    assert (pr.doc_ids, pr.bot_ids) == ([doc_id], [bot_id])
    kinds = {f["kind"] for f in pr.files}
    assert kinds == {"template", "generated", "env_names", "router", "bot"}  # no dependency file
    assert (await db.get(Rag, rag_id)).status == "pr_open"
    assert (await db.get(Document, doc_id)).shipped is True
    bot = await db.get(Bot, bot_id)
    assert (bot.status, bot.pr_number) == ("pr_open", 1)
    ((branch, fs),) = fake.writer.commits
    assert branch == "obot/sangpum-annae" and not any(p.endswith(".npy") for p in fs.files)
    assert fake.embeds == 0


async def test_obot_mode_embeds_and_writes_npy(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user, mode="obot")
    await add_doc(db, rag, "products")
    fake = FakeDeps()
    pr = await _run(sessionmaker, db, await _creating(db, rag), fake)
    assert pr.status == "open" and fake.embeds == 1
    ((_, fs),) = fake.writer.commits
    assert "obot_rag/data/products/embeddings-000.f16.npy" in fs.files
    assert ".gitattributes" in fs.files


async def test_retry_reuses_fill_and_vectors(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user, mode="obot")
    await add_doc(db, rag, "products")
    fake = FakeDeps()
    fake.writer.fail_commit = True
    pr = await _run(sessionmaker, db, await _creating(db, rag), fake)
    assert pr.status == "failed" and pr.error["code"] == "GITHUB_ERROR"
    assert (fake.fills, fake.embeds) == (1, 1)

    fake.writer.fail_commit = False
    await db.refresh(rag)
    pr = await _run(sessionmaker, db, await _creating(db, rag), fake)
    assert pr.status == "open"
    assert (fake.fills, fake.embeds) == (1, 1)  # no second Claude or embedding bill


async def test_update_ships_only_changed_docs_and_removes_deleted(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user, status="changes_pending")
    await add_doc(db, rag, "products", shipped=True)
    changed = await add_doc(db, rag, "faq", shipped=True, changed=True)
    changed_id = changed.doc_id
    rag.deleted_slugs = ["old"]
    await db.commit()
    fake = FakeDeps()
    pr = await _run(sessionmaker, db, await _creating(db, rag, "update"), fake)
    assert pr.status == "open" and pr.doc_ids == [changed_id] and pr.removed_slugs == ["old"]
    ((_, fs),) = fake.writer.commits
    data = {p.split("/")[2] for p in fs.files if p.startswith("obot_rag/data/")}
    assert data == {"faq"} and fs.sync_dirs == ["obot_rag/data/faq", "obot_rag/data/old"]


async def test_bot_pr_changes_only_bot_file(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user, status="merged")
    doc = await add_doc(db, rag, "products", shipped=True)
    bot = await add_bot(db, rag, "shop", [doc.doc_id])
    fake = FakeDeps()
    pr = await _run(sessionmaker, db, await _creating(db, rag, "bot", bot_id=bot.bot_id), fake)
    assert pr.status == "open" and fake.fills == 0
    ((_, fs),) = fake.writer.commits
    assert list(fs.files) == ["obot_rag/bots/shop.md"]


async def test_llm_error_fails_pr_and_never_merged_rag_back_to_draft(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user)
    rag_id = rag.rag_id
    await add_doc(db, rag, "products")
    fake = FakeDeps(fill_error=LlmError("Claude 호출에 실패했어요"))
    pr = await _run(sessionmaker, db, await _creating(db, rag), fake)
    assert pr.status == "failed"
    assert pr.error == {"code": "LLM_ERROR", "message": "Claude 호출에 실패했어요"}
    assert (await db.get(Rag, rag_id)).status == "draft"  # can retry, retarget, or delete


async def test_failed_update_of_merged_rag_is_failed(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user, status="changes_pending")
    rag_id = rag.rag_id
    await add_doc(db, rag, "faq")
    merged = await _creating(db, rag, number=1)
    merged.status = "merged"
    await db.commit()
    fake = FakeDeps(fill_error=LlmError("Claude 호출에 실패했어요"))
    pr = await _run(sessionmaker, db, await _creating(db, rag, "update"), fake)
    assert pr.status == "failed"
    assert (await db.get(Rag, rag_id)).status == "failed"


async def test_failed_first_pr_rag_can_be_deleted(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user)
    rag_id = rag.rag_id
    await add_doc(db, rag, "products")
    fake = FakeDeps(fill_error=LlmError("x"))
    await _run(sessionmaker, db, await _creating(db, rag), fake)
    res = await user_client.client.delete(f"/rags/{rag_id}")
    assert res.status_code == 204


async def test_push_to_open_pr_failure_keeps_open(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user, status="pr_open")
    rag_id = rag.rag_id
    old = await add_doc(db, rag, "products", shipped=True)
    await add_doc(db, rag, "faq")
    pr = await _creating(db, rag, "update", number=7, doc_ids=[old.doc_id])
    old_id = old.doc_id
    fake = FakeDeps()
    fake.writer.fail_commit = True
    pr = await _run(sessionmaker, db, pr, fake)
    assert (pr.status, pr.number, pr.error["code"]) == ("open", 7, "GITHUB_ERROR")
    assert pr.doc_ids == [old_id]
    assert (await db.get(Rag, rag_id)).status == "pr_open"


async def test_update_on_open_pr_does_not_reopen(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user, status="pr_open")
    old = await add_doc(db, rag, "products", shipped=True)
    new = await add_doc(db, rag, "faq")
    old_id, new_id_ = old.doc_id, new.doc_id
    files = [{"path": "obot_rag/router.py", "kind": "template"}]
    pr = await _creating(db, rag, "update", number=7, doc_ids=[old_id], files=files)
    fake = FakeDeps()
    pr = await _run(sessionmaker, db, pr, fake)
    assert pr.status == "open" and pr.number == 7 and fake.writer.pulls == []
    assert pr.doc_ids == [old_id, new_id_]
    assert pr.files[0] == files[0] and len(pr.files) > 1


async def test_default_slots_listed_in_body(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user)
    await add_doc(db, rag, "products")
    fake = FakeDeps()  # the fake fill returns default_slots
    await _run(sessionmaker, db, await _creating(db, rag), fake)
    (body,) = fake.writer.pulls
    assert "## 기본 설정을 쓴 문서" in body and "`products`" in body


async def test_body_has_key_names_not_values(db, sessionmaker, user_client, monkeypatch):
    secret = "obk_live_" + "b2" * 20
    monkeypatch.setenv("OBOT_EMBED_KEY", secret)
    rag = await make_rag(db, user_client.user, mode="obot")
    await add_doc(db, rag, "products")
    fake = FakeDeps()
    await _run(sessionmaker, db, await _creating(db, rag), fake)
    (body,) = fake.writer.pulls
    assert "`OBOT_EMBED_KEY`" in body and secret not in body
    ((_, fs),) = fake.writer.commits
    assert all(secret.encode() not in d for d in fs.files.values())


async def test_names_are_sanitized_in_body(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user)
    doc = await add_doc(db, rag, "products")
    bot = await add_bot(db, rag, "shop", [doc.doc_id])
    bot.name = "봇`\n## 가짜 제목 @team [x](http://e.vil)"
    await db.commit()
    fake = FakeDeps()
    await _run(sessionmaker, db, await _creating(db, rag), fake)
    (body,) = fake.writer.pulls
    assert "\n## 가짜 제목" not in body and "봇 ## 가짜 제목" in body
    assert "@team" not in body and "](http" not in body


async def test_job_ignores_non_creating_pr(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user)
    pr = await _creating(db, rag)
    pr.status = "open"
    await db.commit()
    fake = FakeDeps()
    await _run(sessionmaker, db, pr, fake)
    assert fake.writer.commits == []


@pytest.mark.parametrize("number", [None, 5])
async def test_sweep_marks_interrupted(db, sessionmaker, user_client, number):
    rag = await make_rag(db, user_client.user, status="draft")
    rag_id = rag.rag_id
    pr = await _creating(db, rag, number=number)
    await job.sweep_interrupted(sessionmaker)
    db.expire_all()
    pr = (await db.execute(select(PullRequest))).scalar_one()
    assert pr.error["code"] == "INTERRUPTED"
    rag = await db.get(Rag, rag_id)
    if number is None:
        assert (pr.status, rag.status) == ("failed", "draft")
    else:
        assert (pr.status, rag.status) == ("open", "draft")


async def test_merge_webhook_during_push_wins(app, db, sessionmaker, user_client):
    """The user merges on GitHub while an update is being pushed: the merge must not be lost,
    and the job must not flip the PR back to open."""
    import json

    from app.routers import webhook

    app.dependency_overrides[webhook.get_db_factory] = lambda: sessionmaker
    rag = await make_rag(db, user_client.user, status="pr_open")
    rag_id = rag.rag_id
    old = await add_doc(db, rag, "products", shipped=True)
    new = await add_doc(db, rag, "faq")
    old_id, new_doc_id = old.doc_id, new.doc_id
    pr = await _creating(db, rag, "update", number=7, doc_ids=[old_id])
    fake = FakeDeps()
    real_commit = fake.writer.commit_files

    async def merge_then_commit(branch, base, fs, message):
        payload = {
            "action": "closed",
            "repository": {"full_name": "acme/shop-api"},
            "pull_request": {"number": 7, "merged": True, "head": {"ref": branch}},
        }
        res = await user_client.client.post(
            "/github/webhook",
            content=json.dumps(payload),
            headers={"X-GitHub-Event": "pull_request", "Content-Type": "application/json"},
        )
        assert res.status_code == 204
        return await real_commit(branch, base, fs, message)

    fake.writer.commit_files = merge_then_commit
    pr = await _run(sessionmaker, db, pr, fake)
    assert pr.status == "merged" and pr.doc_ids == [old_id]
    rag = await db.get(Rag, rag_id)
    assert rag.status in ("merged", "changes_pending")
    new = await db.get(Document, new_doc_id)
    assert new.shipped is False  # its commit landed after the merge: still pending


async def test_null_tone_language_rendered_with_defaults(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user)
    doc = await add_doc(db, rag, "products")
    await add_bot(db, rag, "shop", [doc.doc_id], tone=None, language=None)
    fake = FakeDeps()
    pr = await _run(sessionmaker, db, await _creating(db, rag), fake)
    assert pr.status == "open"
    ((_, fs),) = fake.writer.commits
    bot_md = fs.files["obot_rag/bots/shop.md"].decode()
    assert "friendly" in bot_md and "ko" in bot_md


async def test_merge_before_commit_skips_push(db, sessionmaker, user_client):
    rag = await make_rag(db, user_client.user, status="pr_open")
    await add_doc(db, rag, "faq")
    pr = await _creating(db, rag, "update", number=7)
    pr_id = pr.pr_id
    fake = FakeDeps()
    real_fill = fake.fill

    async def fill_then_merge(*args):
        async with sessionmaker() as other:
            (await other.get(PullRequest, pr_id)).status = "merged"
            await other.commit()
        return await real_fill(*args)

    fake.fill = fill_then_merge
    pr = await _run(sessionmaker, db, pr, fake)
    assert pr.status == "merged" and fake.writer.commits == []
