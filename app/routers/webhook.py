"""GitHub webhook handler (spec F-14, §7.3 endpoint 40)."""

import hashlib
import hmac
import json
from collections import OrderedDict

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import keys
from app.config import get_settings
from app.db import get_sessionmaker
from app.errors import ApiError
from app.models import Bot, Document, GithubInstallation, PullRequest, Rag, User, utcnow

router = APIRouter()


def get_db_factory() -> async_sessionmaker[AsyncSession]:
    return get_sessionmaker()


def _verify_signature(body: bytes, signature: str | None) -> bool:
    secret = get_settings().github_webhook_secret
    if not secret or not signature:  # fail closed: an unsigned event could fake a merge (§10)
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


MAX_BODY = 25 * 1024 * 1024  # GitHub caps webhook payloads at 25 MB


async def _read_capped(request: Request) -> bytes:
    """The whole body is needed for the HMAC, but an unsigned client must not fill memory."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise ApiError(413, "FILE_TOO_LARGE", "웹훅 본문이 너무 커요")
    return bytes(body)


# shortcut: per process and lost on restart (one worker, F-17); the handlers are idempotent anyway,
# so a repeat after a restart only redoes the same writes. Use a table if workers ever multiply.
_handled: OrderedDict[str, None] = OrderedDict()
HANDLED_MAX = 10_000


def _mark_handled(delivery: str | None) -> None:
    if delivery:
        _handled[delivery] = None
        while len(_handled) > HANDLED_MAX:
            _handled.popitem(last=False)


async def _handle_once(handler, payload: dict, db_factory, delivery: str | None) -> None:
    """Marked only after success, so a redelivery of a failed event still runs."""
    await handler(payload, db_factory)
    _mark_handled(delivery)


@router.post("/github/webhook", status_code=204)
async def github_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: str | None = Header(None),
    x_github_event: str | None = Header(None),
    x_github_delivery: str | None = Header(None),
    db_factory: async_sessionmaker[AsyncSession] = Depends(get_db_factory),
) -> Response:
    body = await _read_capped(request)
    if not _verify_signature(body, x_hub_signature_256):
        raise ApiError(401, "UNAUTHORIZED", "서명이 맞지 않아요")
    try:
        payload = json.loads(body)
    except ValueError:
        raise ApiError(400, "VALIDATION_ERROR", "웹훅 본문이 JSON이 아니에요") from None
    if x_github_delivery in _handled:  # GitHub redelivers with the same id
        return Response(status_code=204)
    handler = {
        "pull_request": _on_pull_request,
        "installation": _on_installation,
        "installation_repositories": _on_installation,
    }.get(x_github_event or "")
    if handler:
        background_tasks.add_task(_handle_once, handler, payload, db_factory, x_github_delivery)
    return Response(status_code=204)


async def _find_pr(
    db: AsyncSession, head_branch: str, repo_name: str, number: int | None
) -> tuple[PullRequest | None, Rag | None]:
    """The OBot PR with this number and branch in this repo, locked. Branch names repeat across
    repos and forks, so all three must match; a `creating` row with no number yet has no PR on
    GitHub. "creating" with a number: an update is being pushed to the open PR (Task 1 job)."""
    live = ("open", "creating")
    if number is None:
        return None, None
    result = await db.execute(
        select(PullRequest).where(
            PullRequest.number == number,
            PullRequest.branch == head_branch,
            PullRequest.status.in_(live),
        )
    )
    for pr in result.scalars().all():
        rag = await db.get(Rag, pr.rag_id)
        if rag is None or (rag.target or {}).get("repo", "").lower() != repo_name:
            continue
        await keys.lock_rag(db, rag)  # serializes with the PR job's own status writes
        await db.refresh(pr)
        return (pr, rag) if pr.status in live else (None, None)
    return None, None


async def _on_pull_request(payload: dict, db_factory: async_sessionmaker[AsyncSession]) -> None:
    if payload.get("action") != "closed":
        return

    pr_data = payload.get("pull_request", {})
    head_branch: str = pr_data.get("head", {}).get("ref", "")
    merged: bool = pr_data.get("merged", False)
    repo_name: str = (payload.get("repository") or {}).get("full_name", "").lower()
    head_repo = ((pr_data.get("head") or {}).get("repo") or {}).get("full_name", "").lower()
    if head_repo and head_repo != repo_name:
        return  # a fork's PR: OBot only pushes branches to the repo itself
    number = pr_data.get("number")

    async with db_factory() as db:
        pr, rag = await _find_pr(
            db, head_branch, repo_name, number if isinstance(number, int) else None
        )
        if pr is None:
            await db.commit()
            return

        if merged:
            pr.status = "merged"
            # clear only the folders this PR removed; later deletions stay pending
            removed = set(pr.removed_slugs or [])
            rag.deleted_slugs = [s for s in rag.deleted_slugs or [] if s not in removed]

            for doc_id in pr.doc_ids or []:
                doc = await db.get(Document, doc_id)
                if doc:
                    doc.changed = False

            remaining = await db.execute(
                select(Document).where(
                    Document.rag_id == rag.rag_id,
                    Document.changed.is_(True),
                )
            )
            if remaining.scalars().first() is not None:
                rag.status = "changes_pending"
            else:
                rag.status = "merged"

            for bot_id in pr.bot_ids or []:
                bot = await db.get(Bot, bot_id)
                if bot and bot.status == "pr_open":  # edited since the push: stays `modified`
                    bot.status = "merged"

        else:
            pr.status = "closed"

            merged_prs_result = await db.execute(
                select(PullRequest).where(
                    PullRequest.rag_id == rag.rag_id,
                    PullRequest.status == "merged",
                )
            )
            merged_prs = merged_prs_result.scalars().all()
            has_merged_pr = len(merged_prs) > 0

            rag.status = "changes_pending" if has_merged_pr else "draft"

            for bot_id in pr.bot_ids or []:
                bot = await db.get(Bot, bot_id)
                if bot:
                    bot_was_merged = any(bot_id in (p.bot_ids or []) for p in merged_prs)
                    bot.status = "modified" if bot_was_merged else "draft"

        await db.commit()


async def _on_installation(payload: dict, db_factory: async_sessionmaker[AsyncSession]) -> None:
    action = payload.get("action")
    installation = payload.get("installation", {})
    inst_id: int | None = installation.get("id")

    if inst_id is None:
        return

    async with db_factory() as db:
        if action == "deleted":
            existing = await db.get(GithubInstallation, inst_id)
            if existing:
                await db.delete(existing)
        else:
            sender = payload.get("sender", {})
            sender_github_id: int | None = sender.get("id")
            if sender_github_id is None:
                await db.commit()
                return

            user_result = await db.execute(select(User).where(User.github_id == sender_github_id))
            user = user_result.scalars().first()
            if user is None:
                await db.commit()
                return

            existing = await db.get(GithubInstallation, inst_id)
            if existing:
                existing.account = installation.get("account", {}).get("login", existing.account)
                existing.updated_at = utcnow()
            else:
                db.add(
                    GithubInstallation(
                        installation_id=inst_id,
                        user_id=user.user_id,
                        account=installation.get("account", {}).get("login", ""),
                        updated_at=utcnow(),
                    )
                )

        await db.commit()
