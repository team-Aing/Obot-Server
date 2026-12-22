"""GitHub repo/branch listing and app setup (spec F-06, §7.3 endpoints 11, 12, 34, 41)."""

import asyncio
import re

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import github_token, keys
from app.auth import current_user
from app.config import get_settings
from app.db import get_session
from app.errors import ApiError, GitHubUnreachable
from app.github_client import GitHubAppClient
from app.github_port import GitHubPort, get_github
from app.models import GithubInstallation, Rag, User, utcnow

router = APIRouter()

# Rejects //host and \host open-redirect bypasses; auth.py uses the same base pattern
_NEXT_RE = re.compile(r"^/(?![/\\]).*")


def get_app_client() -> GitHubAppClient:
    return GitHubAppClient()


@router.get("/github/repos")
async def list_repos(
    page: int = Query(1, ge=1),
    q: str = Query(""),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    gh: GitHubPort = Depends(get_github),
    app_client: GitHubAppClient = Depends(get_app_client),
):
    cfg = get_settings()
    install_url = f"https://github.com/apps/{cfg.github_app_name}/installations/new"

    if not user.github_id:
        return {
            "repos": [],
            "github_connected": False,
            "connect_url": "/auth/github/login",
            "install_url": install_url,
        }

    if not user.github_access_token_enc:
        # GitHub identity linked but token missing (revoked/expired) — prompt re-auth
        return {
            "repos": [],
            "github_connected": False,
            "connect_url": "/auth/github/login",
            "install_url": install_url,
        }

    user_token = keys.decrypt_value(user.github_access_token_enc)

    inst_result = await db.execute(
        select(GithubInstallation).where(GithubInstallation.user_id == user.user_id)
    )
    installations = inst_result.scalars().all()

    if not installations:
        return {"repos": [], "install_url": install_url}

    rag_result = await db.execute(
        select(Rag.target_repo_id).where(
            Rag.user_id == user.user_id, Rag.target_repo_id.isnot(None)
        )
    )
    used_repo_ids: set[int] = set(rag_result.scalars().all())

    all_repos: list[dict] = []
    failed = 0
    for inst in installations:
        try:
            repos = await app_client.get_installation_repos(inst.installation_id, user_token)
            all_repos.extend(repos)
        except GitHubUnreachable:
            raise
        except ApiError as e:
            if e.code == "GITHUB_TOKEN_INVALID":  # GitHub user tokens expire: ask for a fresh login
                return {
                    "repos": [],
                    "github_connected": False,
                    "connect_url": "/auth/github/login",
                    "install_url": install_url,
                }
            failed += 1

    if failed == len(installations):  # all failed: an empty list would look like "no repos"
        raise ApiError(502, "GITHUB_ERROR", "GitHub 저장소 목록을 가져오지 못했어요")

    # Deduplicate by GitHub repo id
    seen: set[int] = set()
    unique: list[dict] = []
    for r in all_repos:
        if r["id"] not in seen:
            seen.add(r["id"])
            unique.append(r)

    if q:
        unique = [r for r in unique if q.lower() in r["full_name"].lower()]

    # Recently-used first; within each group, sort descending by pushed_at
    recently_used_repos = [r for r in unique if r["id"] in used_repo_ids]
    other_repos = [r for r in unique if r["id"] not in used_repo_ids]
    recently_used_repos.sort(key=lambda r: r.get("pushed_at") or "", reverse=True)
    other_repos.sort(key=lambda r: r.get("pushed_at") or "", reverse=True)
    sorted_repos = recently_used_repos + other_repos

    page_size = 30
    paged = sorted_repos[(page - 1) * page_size : page * page_size]

    async def _safe_find_fastapi(r: dict) -> str | None:
        try:
            return await gh.find_fastapi_app(r["full_name"], r.get("default_branch", "main"))
        except ApiError:
            return None

    fastapi_apps = await asyncio.gather(*[_safe_find_fastapi(r) for r in paged])

    repo_list = [
        {
            "full_name": r["full_name"],
            "default_branch": r.get("default_branch", "main"),
            "private": r.get("private", False),
            "language": r.get("language"),
            "fastapi_app": fa,
            "pushed_at": r.get("pushed_at"),
            "recently_used": r["id"] in used_repo_ids,
        }
        for r, fa in zip(paged, fastapi_apps, strict=False)
    ]

    return {"repos": repo_list, "install_url": install_url}


@router.get("/github/repos/{owner}/{repo}/branches")
async def list_repo_branches(
    owner: str,
    repo: str,
    gh: GitHubPort = Depends(get_github),
):
    full_name = f"{owner}/{repo}"
    repo_info = await gh.get_repo(full_name)
    if repo_info is None:
        raise ApiError(403, "FORBIDDEN", "저장소에 접근할 수 없어요")
    branches = await gh.list_branches(full_name)
    return {"branches": branches}


@router.get("/github/installations")
async def list_installations(
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    app_client: GitHubAppClient = Depends(get_app_client),
):
    """The user's GitHub App installations with their repo counts (F-18, §7.3 #34)."""
    installations = (
        await db.scalars(
            select(GithubInstallation)
            .where(GithubInstallation.user_id == user.user_id)
            .order_by(GithubInstallation.account)
        )
    ).all()
    counts = {i.installation_id: i.repo_count for i in installations}  # last known, if GitHub fails
    if installations and user.github_access_token_enc:
        await github_token.ensure_fresh(db, user)
        token = keys.decrypt_value(user.github_access_token_enc)
        for inst_id in counts:
            try:
                counts[inst_id] = len(await app_client.get_installation_repos(inst_id, token))
            except ApiError as e:
                if e.code == "GITHUB_TOKEN_INVALID" or isinstance(e, GitHubUnreachable):
                    break  # the rest would fail the same way
                continue
            # not through the ORM row: a webhook may have deleted it meanwhile
            await db.execute(
                update(GithubInstallation)
                .where(GithubInstallation.installation_id == inst_id)
                .values(repo_count=counts[inst_id])
                .execution_options(synchronize_session=False)
            )
            await db.commit()
    return {
        "installations": [
            {"account": i.account, "repo_count": counts[i.installation_id]} for i in installations
        ],
        "install_url": f"https://github.com/apps/{get_settings().github_app_name}/installations/new",
    }


@router.get("/github/app/setup")
async def github_app_setup(
    installation_id: int | None = Query(None),
    setup_action: str | None = Query(None),
    next_url: str | None = Query(None, alias="next"),
    # GitHub hands back the install link's `?state=` here: the client puts the wizard path in it
    state: str | None = Query(None),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    app_client: GitHubAppClient = Depends(get_app_client),
):
    if user.github_access_token_enc:
        try:
            await github_token.ensure_fresh(db, user)
            user_token = keys.decrypt_value(user.github_access_token_enc)
            installations_data = await app_client.get_user_installations(user_token)
            incoming_ids: set[int] = set()
            for inst in installations_data:
                inst_id = inst["id"]
                incoming_ids.add(inst_id)
                existing = await db.get(GithubInstallation, inst_id)
                if existing:
                    existing.account = inst["account"]["login"]
                    existing.repo_count = inst.get("app_repositories_count", 0)
                    existing.updated_at = utcnow()
                else:
                    db.add(
                        GithubInstallation(
                            installation_id=inst_id,
                            user_id=user.user_id,
                            account=inst["account"]["login"],
                            repo_count=inst.get("app_repositories_count", 0),
                            updated_at=utcnow(),
                        )
                    )
            existing_result = await db.execute(
                select(GithubInstallation).where(GithubInstallation.user_id == user.user_id)
            )
            for existing_inst in existing_result.scalars().all():
                if existing_inst.installation_id not in incoming_ids:
                    await db.delete(existing_inst)
            await db.commit()
        except ApiError:
            await db.rollback()

    redirect_to = next((u for u in (next_url, state) if u and _NEXT_RE.match(u)), None)
    if redirect_to is None:
        return RedirectResponse("/", status_code=302)
    if setup_action in ("install", "update"):  # the wizard shows "레포가 연결됐어요" from it
        sep = "&" if "?" in redirect_to else "?"
        redirect_to = f"{redirect_to}{sep}setup_action={setup_action}"
    return RedirectResponse(redirect_to, status_code=302)
