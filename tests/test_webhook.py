"""Tests for POST /github/webhook (spec F-14, §7.3 endpoint 40)."""

import hashlib
import hmac
import json

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Bot, Document, GithubInstallation, PullRequest, Rag, new_id, utcnow
from tests.conftest import make_user

REPO = "acme/shop"


def _sign(body: bytes, secret: str = "test_secret") -> str:  # noqa: S107
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _post_webhook(client, payload: dict, *, event: str, secret: str = "test_secret"):  # noqa: S107
    if event == "pull_request":
        payload = {"repository": {"full_name": REPO}} | payload
    body = json.dumps(payload).encode()
    return client.post(
        "/github/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign(body, secret),
            "X-GitHub-Event": event,
        },
        follow_redirects=False,
    )


@pytest.fixture(autouse=True)
def webhook_secret(monkeypatch):
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "test_secret")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def webhook_app(app, sessionmaker):
    """App with get_db_factory overridden to use the test sessionmaker."""
    from app.routers.webhook import get_db_factory

    app.dependency_overrides[get_db_factory] = lambda: sessionmaker
    return app


@pytest.fixture
async def webhook_client(webhook_app) -> httpx.AsyncClient:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=webhook_app), base_url="http://test"
    ) as c:
        yield c


# ── Helpers ────────────────────────────────────────────────────────────────────


async def _make_rag(db: AsyncSession, user_id: str, *, status: str = "pr_open") -> Rag:
    rag = Rag(
        rag_id=new_id("rag_"),
        user_id=user_id,
        name="shop",
        status=status,
        embedding_mode="obot",
        target={"repo": REPO, "base_branch": "main", "head_branch": "obot/shop"},
    )
    db.add(rag)
    await db.flush()
    return rag


async def _make_pr(
    db: AsyncSession,
    rag_id: str,
    *,
    branch: str = "obot/shop",
    status: str = "open",
    doc_ids: list[str] | None = None,
    bot_ids: list[str] | None = None,
    number: int | None = 1,
) -> PullRequest:
    pr = PullRequest(
        number=number,
        pr_id=new_id("pr_"),
        rag_id=rag_id,
        type="create",
        status=status,
        branch=branch,
        doc_ids=doc_ids or [],
        bot_ids=bot_ids or [],
    )
    db.add(pr)
    await db.flush()
    return pr


async def _make_doc(db: AsyncSession, rag_id: str, *, changed: bool = False) -> Document:
    doc_id = new_id("doc_")
    doc = Document(
        doc_id=doc_id,
        rag_id=rag_id,
        name="상품목록",
        slug=doc_id,
        filename="products.csv",
        format="csv",
        changed=changed,
    )
    db.add(doc)
    await db.flush()
    return doc


async def _make_bot(db: AsyncSession, rag_id: str, user_id: str, *, status: str = "pr_open") -> Bot:
    bot = Bot(
        bot_id=new_id("bot_"),
        user_id=user_id,
        rag_id=rag_id,
        name="shop-bot",
        slug="shop-bot",
        doc_ids=[],
        system_prompt="",
        status=status,
    )
    db.add(bot)
    await db.flush()
    return bot


# ── Signature verification ─────────────────────────────────────────────────────


async def test_webhook_invalid_signature(webhook_client):
    """Wrong HMAC → 401."""
    payload = {"action": "ping"}
    body = json.dumps(payload).encode()
    r = await webhook_client.post(
        "/github/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=deadbeef",
            "X-GitHub-Event": "ping",
        },
    )
    assert r.status_code == 401


async def test_webhook_missing_signature(webhook_client):
    """Secret configured but no signature header → 401."""
    payload = {"action": "ping"}
    r = await webhook_client.post(
        "/github/webhook",
        json=payload,
        headers={"X-GitHub-Event": "ping"},
    )
    assert r.status_code == 401


async def test_webhook_no_secret_rejects_all(app, sessionmaker, monkeypatch):
    """Without GITHUB_WEBHOOK_SECRET nothing can be verified, so nothing is accepted (fail closed):
    an unsigned `closed`/`merged` event would otherwise rewrite PR, RAG, and bot statuses."""
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "")
    get_settings.cache_clear()

    from app.routers.webhook import get_db_factory

    app.dependency_overrides[get_db_factory] = lambda: sessionmaker
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        r = await c.post(
            "/github/webhook",
            json={"action": "ping"},
            headers={"X-GitHub-Event": "ping"},
        )
    assert r.status_code == 401


async def test_webhook_valid_signature_returns_204(webhook_client):
    """Valid signature → 204."""
    payload = {"action": "ping"}
    r = await _post_webhook(webhook_client, payload, event="ping")
    assert r.status_code == 204


# ── pull_request: merged ───────────────────────────────────────────────────────


async def test_pr_merged_updates_statuses(webhook_client, db):
    """PR merged → PR/RAG/Bot all set to merged."""
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    bot = await _make_bot(db, rag.rag_id, user.user_id)
    pr = await _make_pr(db, rag.rag_id, branch="obot/shop", bot_ids=[bot.bot_id])
    await db.commit()

    payload = {
        "action": "closed",
        "pull_request": {
            "number": 1,
            "head": {"ref": "obot/shop"},
            "base": {"repo": {"full_name": "acme/shop"}},
            "merged": True,
        },
    }
    r = await _post_webhook(webhook_client, payload, event="pull_request")
    assert r.status_code == 204

    await db.refresh(pr)
    await db.refresh(rag)
    await db.refresh(bot)
    assert pr.status == "merged"
    assert rag.status == "merged"
    assert bot.status == "merged"


async def test_pr_merged_clears_document_changed_flag(webhook_client, db):
    """Merged PR clears the changed flag on its included documents."""
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    doc = await _make_doc(db, rag.rag_id, changed=True)
    await _make_pr(db, rag.rag_id, doc_ids=[doc.doc_id])
    await db.commit()

    payload = {
        "action": "closed",
        "pull_request": {
            "number": 1,
            "head": {"ref": "obot/shop"},
            "base": {"repo": {"full_name": "acme/shop"}},
            "merged": True,
        },
    }
    r = await _post_webhook(webhook_client, payload, event="pull_request")
    assert r.status_code == 204

    await db.refresh(doc)
    assert doc.changed is False


async def test_pr_merged_rag_changes_pending_when_other_docs_still_changed(webhook_client, db):
    """If docs outside the PR are still changed after merge, RAG → changes_pending."""
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    doc_in_pr = await _make_doc(db, rag.rag_id, changed=True)
    # This doc is NOT in the PR → still changed after PR merges
    await _make_doc(db, rag.rag_id, changed=True)
    await _make_pr(db, rag.rag_id, doc_ids=[doc_in_pr.doc_id])
    await db.commit()

    payload = {
        "action": "closed",
        "pull_request": {
            "number": 1,
            "head": {"ref": "obot/shop"},
            "base": {"repo": {"full_name": "acme/shop"}},
            "merged": True,
        },
    }
    r = await _post_webhook(webhook_client, payload, event="pull_request")
    assert r.status_code == 204

    await db.refresh(rag)
    assert rag.status == "changes_pending"


# ── pull_request: closed without merge ────────────────────────────────────────


async def test_pr_closed_unmerged_first_pr_resets_to_draft(webhook_client, db):
    """Closed without merge (no prior merged PRs) → RAG draft, bot draft."""
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    bot = await _make_bot(db, rag.rag_id, user.user_id)
    pr = await _make_pr(db, rag.rag_id, branch="obot/shop", bot_ids=[bot.bot_id])
    await db.commit()

    payload = {
        "action": "closed",
        "pull_request": {
            "number": 1,
            "head": {"ref": "obot/shop"},
            "base": {"repo": {"full_name": "acme/shop"}},
            "merged": False,
        },
    }
    r = await _post_webhook(webhook_client, payload, event="pull_request")
    assert r.status_code == 204

    await db.refresh(pr)
    await db.refresh(rag)
    await db.refresh(bot)
    assert pr.status == "closed"
    assert rag.status == "draft"
    assert bot.status == "draft"


async def test_pr_closed_unmerged_subsequent_pr_reverts_to_changes_pending(webhook_client, db):
    """Closed without merge (prior merged PR exists) → RAG changes_pending, bot modified."""
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    bot = await _make_bot(db, rag.rag_id, user.user_id)
    # Simulate a previous merged PR that included this bot
    old_pr = await _make_pr(
        db, rag.rag_id, branch="obot/shop-1", status="merged", bot_ids=[bot.bot_id]
    )
    old_pr.status = "merged"
    new_pr = await _make_pr(db, rag.rag_id, branch="obot/shop-2", bot_ids=[bot.bot_id], number=2)
    await db.commit()

    payload = {
        "action": "closed",
        "pull_request": {
            "number": 2,
            "head": {"ref": "obot/shop-2"},
            "base": {"repo": {"full_name": "acme/shop"}},
            "merged": False,
        },
    }
    r = await _post_webhook(webhook_client, payload, event="pull_request")
    assert r.status_code == 204

    await db.refresh(new_pr)
    await db.refresh(rag)
    await db.refresh(bot)
    assert new_pr.status == "closed"
    assert rag.status == "changes_pending"
    assert bot.status == "modified"


async def test_pr_webhook_ignores_unknown_branch(webhook_client, db):
    """Webhook for a branch OBot doesn't track → 204 with no DB changes."""
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    await db.commit()

    payload = {
        "action": "closed",
        "pull_request": {
            "number": 99,
            "head": {"ref": "feature/unrelated"},
            "base": {"repo": {"full_name": "acme/shop"}},
            "merged": True,
        },
    }
    r = await _post_webhook(webhook_client, payload, event="pull_request")
    assert r.status_code == 204
    # RAG status unchanged
    await db.refresh(rag)
    assert rag.status == "pr_open"


# ── installation events ────────────────────────────────────────────────────────


async def test_installation_created_adds_row(webhook_client, db):
    """installation created event upserts a GithubInstallation row."""
    user = await make_user(db)
    await db.commit()

    payload = {
        "action": "created",
        "installation": {
            "id": 777,
            "account": {"login": "acme"},
            "app_repositories_count": 3,
        },
        "sender": {"id": user.github_id, "login": user.github_login},
    }
    r = await _post_webhook(webhook_client, payload, event="installation")
    assert r.status_code == 204

    result = await db.execute(
        select(GithubInstallation).where(GithubInstallation.installation_id == 777)
    )
    inst = result.scalars().first()
    assert inst is not None
    assert inst.account == "acme"
    assert inst.user_id == user.user_id


async def test_installation_deleted_removes_row(webhook_client, db):
    """installation deleted event removes the GithubInstallation row."""
    user = await make_user(db)
    db.add(
        GithubInstallation(
            installation_id=888,
            user_id=user.user_id,
            account="acme",
            updated_at=utcnow(),
        )
    )
    await db.commit()

    payload = {
        "action": "deleted",
        "installation": {"id": 888, "account": {"login": "acme"}},
        "sender": {"id": user.github_id},
    }
    r = await _post_webhook(webhook_client, payload, event="installation")
    assert r.status_code == 204

    result = await db.execute(
        select(GithubInstallation).where(GithubInstallation.installation_id == 888)
    )
    assert result.scalars().first() is None


async def test_pr_merged_clears_deleted_slugs(webhook_client, db):
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    rag.deleted_slugs = ["faq", "later"]
    pr = await _make_pr(db, rag.rag_id, branch="obot/shop")
    pr.removed_slugs = ["faq"]
    await db.commit()
    payload = {
        "action": "closed",
        "pull_request": {
            "number": 1,
            "head": {"ref": "obot/shop"},
            "base": {"repo": {"full_name": "acme/shop"}},
            "merged": True,
        },
    }
    assert (await _post_webhook(webhook_client, payload, event="pull_request")).status_code == 204
    await db.refresh(rag)
    assert rag.deleted_slugs == ["later"]  # deleted after this PR's commit: still pending


async def test_pr_webhook_matches_repo_not_just_branch(webhook_client, db):
    """Branch names repeat across repos (same RAG name, different users)."""
    rag_a = await _make_rag(db, (await make_user(db, login="a")).user_id)
    rag_b = await _make_rag(db, (await make_user(db, login="b")).user_id)
    rag_b.target = {**rag_b.target, "repo": "someone/else"}
    pr_a = await _make_pr(db, rag_a.rag_id)
    pr_b = await _make_pr(db, rag_b.rag_id)
    await db.commit()
    payload = {
        "action": "closed",
        "repository": {"full_name": "Someone/Else"},
        "pull_request": {"number": 1, "merged": True, "head": {"ref": pr_b.branch}},
    }
    res = await _post_webhook(webhook_client, payload, event="pull_request")
    assert res.status_code == 204
    await db.refresh(pr_a)
    await db.refresh(pr_b)
    assert (pr_a.status, pr_b.status) == ("open", "merged")


async def test_pr_webhook_ignores_fork_and_other_numbers(webhook_client, db):
    """A fork PR with the same branch name, or another PR number, never touches OBot's PR."""
    rag = await _make_rag(db, (await make_user(db)).user_id)
    pr = await _make_pr(db, rag.rag_id)
    creating = await _make_pr(db, rag.rag_id, branch="obot/new", status="creating", number=None)
    await db.commit()
    for pr_data in (
        {"number": 1, "head": {"ref": "obot/shop", "repo": {"full_name": "evil/shop"}}},
        {"number": 5, "head": {"ref": "obot/shop"}},
        {"number": 6, "head": {"ref": "obot/new"}},
    ):
        payload = {"action": "closed", "pull_request": pr_data | {"merged": True}}
        res = await _post_webhook(webhook_client, payload, event="pull_request")
        assert res.status_code == 204
    await db.refresh(pr)
    await db.refresh(creating)
    assert (pr.status, creating.status) == ("open", "creating")


async def test_pr_merged_keeps_bot_edited_after_push_modified(webhook_client, db):
    """A bot edited while its PR was open did not ship the edit: it stays modified."""
    user = await make_user(db)
    rag = await _make_rag(db, user.user_id)
    bot = await _make_bot(db, rag.rag_id, user.user_id)
    bot.status = "modified"
    await _make_pr(db, rag.rag_id, bot_ids=[bot.bot_id])
    await db.commit()
    payload = {
        "action": "closed",
        "pull_request": {
            "number": 1,
            "head": {"ref": "obot/shop"},
            "base": {"repo": {"full_name": "acme/shop"}},
            "merged": True,
        },
    }
    assert (await _post_webhook(webhook_client, payload, event="pull_request")).status_code == 204
    await db.refresh(bot)
    assert bot.status == "modified"


async def test_webhook_signed_non_json_is_400(webhook_client):
    body = b"not json"
    r = await webhook_client.post(
        "/github/webhook",
        content=body,
        headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": _sign(body)},
    )
    assert r.status_code == 400


async def test_webhook_body_is_capped_before_the_signature_check(webhook_client, monkeypatch):
    from app.routers import webhook as webhook_api

    monkeypatch.setattr(webhook_api, "MAX_BODY", 100)
    body = b"x" * 101
    r = await webhook_client.post(
        "/github/webhook",
        content=body,
        headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": _sign(body)},
    )
    assert r.status_code == 413


async def _deliver(client, delivery: str):
    body = json.dumps({"action": "closed", "repository": {"full_name": REPO}}).encode()
    return await client.post(
        "/github/webhook",
        content=body,
        headers={
            "X-Hub-Signature-256": _sign(body),
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": delivery,
        },
    )


async def test_same_delivery_id_is_handled_once(webhook_client, monkeypatch):
    from collections import OrderedDict

    from app.routers import webhook as webhook_api

    monkeypatch.setattr(webhook_api, "_handled", OrderedDict())
    seen = []

    async def handler(payload, factory):
        seen.append(payload["action"])

    monkeypatch.setattr(webhook_api, "_on_pull_request", handler)
    for delivery in ("d-1", "d-1", "d-2"):
        assert (await _deliver(webhook_client, delivery)).status_code == 204
    assert seen == ["closed", "closed"]  # d-1 once, d-2 once


async def test_failed_delivery_runs_again_on_redelivery(webhook_client, monkeypatch):
    from collections import OrderedDict

    from app.routers import webhook as webhook_api

    monkeypatch.setattr(webhook_api, "_handled", OrderedDict())
    attempts = []

    async def flaky(payload, factory):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("db down")

    monkeypatch.setattr(webhook_api, "_on_pull_request", flaky)
    with pytest.raises(RuntimeError):  # ASGITransport re-raises background task errors
        await _deliver(webhook_client, "d-9")
    assert (await _deliver(webhook_client, "d-9")).status_code == 204
    assert len(attempts) == 2


def test_handled_ids_are_bounded(monkeypatch):
    from collections import OrderedDict

    from app.routers import webhook as webhook_api

    monkeypatch.setattr(webhook_api, "_handled", OrderedDict())
    monkeypatch.setattr(webhook_api, "HANDLED_MAX", 2)
    for d in ("a", "b", "c"):
        webhook_api._mark_handled(d)
    assert list(webhook_api._handled) == ["b", "c"]
