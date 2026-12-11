"""GitHub OAuth login/callback and session logout (spec §4.2, F-02)."""

import re
from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.auth import create_session, current_session, optional_user, require_csrf
from app.config import get_settings
from app.db import get_session
from app.errors import ApiError
from app.models import User, UserSession, new_id
from app.oauth_state import consume_state, create_state

router = APIRouter(prefix="/auth", tags=["auth"])

_NEXT_RE = re.compile(r"^/(?!/).*")


async def get_github_http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


@router.get("/github/login")
async def github_login(
    next: str | None = Query(None),
    db: AsyncSession = Depends(get_session),
    opt_user: User | None = Depends(optional_user),
) -> RedirectResponse:
    if next is not None and not _NEXT_RE.match(next):
        raise ApiError(400, "VALIDATION_ERROR", "next 파라미터가 유효하지 않아요")
    raw = await create_state(db, "github", next_url=next, user_id=opt_user and opt_user.user_id)
    await db.commit()
    cfg = get_settings()
    url = f"https://github.com/login/oauth/authorize?client_id={cfg.github_client_id}&state={raw}"
    return RedirectResponse(url, status_code=302)


@router.get("/github/callback")
async def github_callback(
    code: str = Query(...),
    state: str = Query(...),
    db: AsyncSession = Depends(get_session),
    github_http: httpx.AsyncClient = Depends(get_github_http),
) -> RedirectResponse:
    state_row = await consume_state(db, state, "github")
    cfg = get_settings()

    # Exchange code for access token
    token_res = await github_http.post(
        "https://github.com/login/oauth/access_token",
        json={
            "client_id": cfg.github_client_id,
            "client_secret": cfg.github_client_secret,
            "code": code,
        },
        headers={"Accept": "application/json"},
    )
    if token_res.status_code != 200 or not (access_token := token_res.json().get("access_token")):
        raise ApiError(502, "GITHUB_ERROR", "GitHub 토큰 교환에 실패했어요")

    # Fetch GitHub user profile
    user_res = await github_http.get(
        "https://api.github.com/user",
        headers={
            "Authorization": f"token {access_token}",
            "Accept": "application/vnd.github.v3+json",
        },
    )
    if user_res.status_code != 200:
        raise ApiError(502, "GITHUB_ERROR", "GitHub 사용자 정보를 가져오지 못했어요")
    gh = user_res.json()
    github_id: int = gh["id"]
    github_login_name: str = gh["login"]
    enc_token = keys.encrypt_value(access_token)

    if state_row.user_id:
        # Identity-link flow: add GitHub identity to an already-signed-in user
        link_user = await db.get(User, state_row.user_id)
        if link_user is None:
            raise ApiError(400, "VALIDATION_ERROR", "유효하지 않은 state 파라미터예요")
        conflict_q = await db.execute(select(User).where(User.github_id == github_id))
        conflict = conflict_q.scalars().first()
        if conflict is not None and conflict.user_id != link_user.user_id:
            raise ApiError(409, "CONFLICT", "이미 다른 계정에 연결된 GitHub 계정이에요")
        link_user.github_id = github_id
        link_user.github_login = github_login_name
        link_user.github_access_token_enc = enc_token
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
        # is_new not reset here — stays True until the client clears it via onboarding flow

    if github_login_name.lower() in cfg.admin_github_logins:
        user.role = "admin"

    user.github_access_token_enc = enc_token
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
