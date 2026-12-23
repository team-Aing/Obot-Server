"""GitHub OAuth login/callback, session logout (spec §4.2, F-02)."""

import re
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import github_token
from app.auth import create_session, current_session, optional_user, require_csrf
from app.config import get_settings
from app.db import get_session
from app.errors import ApiError
from app.models import User, UserSession, new_id
from app.oauth_state import consume_state, create_state

router = APIRouter(prefix="/auth", tags=["auth"])

_NEXT_RE = re.compile(r"^/(?![/\\]).*")


def _callback_base(request: Request) -> str:
    """Return the base URL for OAuth callbacks, preferring OBOT_PUBLIC_URL when set."""
    pub = get_settings().obot_public_url
    return pub if pub else str(request.base_url).rstrip("/")


async def get_github_http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


async def _provider_json(request, code: str, message: str) -> dict:
    """One OAuth provider call: network errors, non-200 and non-JSON replies all become 502."""
    try:
        res = await request
        data = res.json() if res.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        data = None
    if not isinstance(data, dict):
        raise ApiError(502, code, message)
    return data


@router.get("/github/login")
async def github_login(
    next: str | None = Query(None),
    db: AsyncSession = Depends(get_session),
    opt_user: User | None = Depends(optional_user),
) -> RedirectResponse:
    if next is not None and not _NEXT_RE.match(next):
        raise ApiError(400, "VALIDATION_ERROR", "next 파라미터가 유효하지 않아요")
    # a suspended session starts a plain login, not a link: the GitHub account chosen decides
    suspended = opt_user is not None and opt_user.suspended_at is not None
    link_id = opt_user.user_id if opt_user and not suspended else None
    raw = await create_state(db, "github", next_url=next, user_id=link_id)
    await db.commit()
    cfg = get_settings()
    url = f"https://github.com/login/oauth/authorize?client_id={cfg.github_client_id}&state={raw}"
    if suspended:  # else GitHub silently picks the suspended account again
        url += "&prompt=select_account"
    return RedirectResponse(url, status_code=302)


@router.get("/github/callback")
async def github_callback(
    state: str = Query(...),
    code: str | None = Query(None),
    error: str | None = Query(None),
    db: AsyncSession = Depends(get_session),
    github_http: httpx.AsyncClient = Depends(get_github_http),
) -> RedirectResponse:
    if error or not code:
        raise ApiError(400, "GITHUB_ERROR", "GitHub 인증에 실패했어요")
    state_row = await consume_state(db, state, "github")
    cfg = get_settings()

    # Exchange code for access token
    exchange_failed = "GitHub 토큰 교환에 실패했어요"
    token = await _provider_json(
        github_http.post(
            "https://github.com/login/oauth/access_token",
            json={
                "client_id": cfg.github_client_id,
                "client_secret": cfg.github_client_secret,
                "code": code,
            },
            headers={"Accept": "application/json"},
        ),
        "GITHUB_ERROR",
        exchange_failed,
    )
    if not (access_token := token.get("access_token")):
        raise ApiError(502, "GITHUB_ERROR", exchange_failed)

    # Fetch GitHub user profile
    profile_failed = "GitHub 사용자 정보를 가져오지 못했어요"
    gh = await _provider_json(
        github_http.get(
            "https://api.github.com/user",
            headers={
                "Authorization": f"token {access_token}",
                "Accept": "application/vnd.github.v3+json",
            },
        ),
        "GITHUB_ERROR",
        profile_failed,
    )
    github_id = gh.get("id")
    github_login_name = gh.get("login")
    if not isinstance(github_id, int) or not isinstance(github_login_name, str):
        raise ApiError(502, "GITHUB_ERROR", profile_failed)

    if state_row.user_id:
        # Identity-link flow: add GitHub identity to an already-signed-in user
        link_user = await db.get(User, state_row.user_id)
        if link_user is None:
            raise ApiError(400, "VALIDATION_ERROR", "유효하지 않은 state 파라미터예요")
        # Moving to another GitHub id would free the suspended one for a new account (F-20)
        if link_user.suspended_at is not None and link_user.github_id != github_id:
            raise ApiError(403, "ACCOUNT_SUSPENDED", link_user.suspended_reason)
        conflict_q = await db.execute(select(User).where(User.github_id == github_id))
        conflict = conflict_q.scalars().first()
        if conflict is not None and conflict.user_id != link_user.user_id:
            raise ApiError(409, "CONFLICT", "이미 다른 계정에 연결된 GitHub 계정이에요")
        link_user.github_id = github_id
        link_user.github_login = github_login_name
        github_token.store(link_user, token)
        await db.commit()
        return RedirectResponse(state_row.next_url or "/", status_code=302)

    # Normal login: find or create user
    result = await db.execute(select(User).where(User.github_id == github_id))
    user = result.scalars().first()
    is_new = user is None

    if is_new:
        user = User(
            user_id=new_id("u_"),
            github_id=github_id,
            github_login=github_login_name,
            name=gh.get("name") or github_login_name,
            avatar_url=gh.get("avatar_url"),
            is_new=True,
        )
        db.add(user)
        await db.flush()
    else:
        user.github_login = github_login_name
        user.name = gh.get("name") or github_login_name
        user.avatar_url = gh.get("avatar_url")
        user.is_new = False

    if github_login_name.lower() in cfg.admin_github_logins:
        user.role = "admin"
    elif user.role == "admin":  # taken off ADMIN_GITHUB_LOGINS: the next login drops the role
        user.role = "user"

    github_token.store(user, token)
    session_token = await create_session(db, user)
    await db.commit()

    response = RedirectResponse(
        state_row.next_url or ("/welcome" if user.is_new else "/"),
        status_code=302,
    )
    response.set_cookie(
        cfg.session_cookie, session_token, httponly=True, secure=True, samesite="lax"
    )
    return response


@router.post("/logout", status_code=204)
async def logout(
    response: Response,
    sess: UserSession = Depends(current_session),
    _csrf: None = Depends(require_csrf),
    db: AsyncSession = Depends(get_session),
) -> None:
    await db.delete(sess)
    await db.commit()
    response.delete_cookie(
        get_settings().session_cookie, httponly=True, secure=True, samesite="lax"
    )
