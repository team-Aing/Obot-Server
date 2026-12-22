"""GitHub and DataGSM OAuth login/callback, session logout (spec §4.2, F-02)."""

import base64
import hashlib
import hmac as _hmac_mod
import re
from collections.abc import AsyncIterator
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Query, Request, Response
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

_NEXT_RE = re.compile(r"^/(?![/\\]).*")


def _derive_code_verifier(raw_state: str) -> str:
    """Derive PKCE code_verifier from the raw state token — no extra DB column needed."""
    h = _hmac_mod.new(raw_state.encode(), b"pkce", hashlib.sha256)
    return base64.urlsafe_b64encode(h.digest()).rstrip(b"=").decode()


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _callback_base(request: Request) -> str:
    """Return the base URL for OAuth callbacks, preferring OBOT_PUBLIC_URL when set."""
    pub = get_settings().obot_public_url
    return pub if pub else str(request.base_url).rstrip("/")


async def get_github_http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


async def get_datagsm_http() -> AsyncIterator[httpx.AsyncClient]:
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
    raw = await create_state(db, "github", next_url=next, user_id=opt_user and opt_user.user_id)
    await db.commit()
    cfg = get_settings()
    url = f"https://github.com/login/oauth/authorize?client_id={cfg.github_client_id}&state={raw}"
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
    elif user.role == "admin":  # taken off ADMIN_GITHUB_LOGINS: the next login drops the role
        user.role = "user"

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


# ── DataGSM OAuth ──────────────────────────────────────────────────────────────


@router.get("/datagsm/login")
async def datagsm_login(
    request: Request,
    next: str | None = Query(None),
    db: AsyncSession = Depends(get_session),
    opt_user: User | None = Depends(optional_user),
) -> RedirectResponse:
    if next is not None and not _NEXT_RE.match(next):
        raise ApiError(400, "VALIDATION_ERROR", "next 파라미터가 유효하지 않아요")
    raw = await create_state(db, "datagsm", next_url=next, user_id=opt_user and opt_user.user_id)
    await db.commit()
    code_verifier = _derive_code_verifier(raw)
    code_challenge = _pkce_challenge(code_verifier)
    cfg = get_settings()
    redirect_uri = _callback_base(request) + "/auth/datagsm/callback"
    url = (
        cfg.datagsm_auth_url
        + "?"
        + urlencode(
            {
                "client_id": cfg.datagsm_client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "openid datagsm:account_read datagsm:student_read",
                "state": raw,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
    )
    return RedirectResponse(url, status_code=302)


@router.get("/datagsm/callback")
async def datagsm_callback(
    request: Request,
    state: str = Query(...),
    code: str | None = Query(None),
    error: str | None = Query(None),
    db: AsyncSession = Depends(get_session),
    datagsm_http: httpx.AsyncClient = Depends(get_datagsm_http),
) -> RedirectResponse:
    if error or not code:
        raise ApiError(400, "DATAGSM_ERROR", "DataGSM 인증에 실패했어요")
    state_row = await consume_state(db, state, "datagsm")
    code_verifier = _derive_code_verifier(state)
    cfg = get_settings()
    redirect_uri = _callback_base(request) + "/auth/datagsm/callback"

    # Exchange code for access token
    exchange_failed = "DataGSM 토큰 교환에 실패했어요"
    token = await _provider_json(
        datagsm_http.post(
            cfg.datagsm_token_url,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": cfg.datagsm_client_id,
                "client_secret": cfg.datagsm_client_secret,
                "code_verifier": code_verifier,
            },
        ),
        "DATAGSM_ERROR",
        exchange_failed,
    )
    if not (access_token := token.get("access_token")):
        raise ApiError(502, "DATAGSM_ERROR", exchange_failed)

    # Fetch user info
    info_failed = "DataGSM 사용자 정보를 가져오지 못했어요"
    info = await _provider_json(
        datagsm_http.get(
            cfg.datagsm_userinfo_url,
            headers={"Authorization": f"Bearer {access_token}"},
        ),
        "DATAGSM_ERROR",
        info_failed,
    )
    sub = info.get("sub")
    if not sub or not isinstance(sub, str):
        raise ApiError(502, "DATAGSM_ERROR", info_failed)
    student = info.get("student") or {}
    teacher = info.get("teacher") or {}
    name = student.get("name") or teacher.get("name") or info.get("email", sub)

    if state_row.user_id:
        # Identity-link flow: add DataGSM identity to an already-signed-in user
        link_user = await db.get(User, state_row.user_id)
        if link_user is None:
            raise ApiError(400, "VALIDATION_ERROR", "유효하지 않은 state 파라미터예요")
        conflict_q = await db.execute(select(User).where(User.datagsm_id == sub))
        conflict = conflict_q.scalars().first()
        if conflict is not None and conflict.user_id != link_user.user_id:
            raise ApiError(409, "CONFLICT", "이미 다른 계정에 연결된 DataGSM 계정이에요")
        link_user.datagsm_id = sub
        link_user.name = name
        await db.commit()
        return RedirectResponse(state_row.next_url or "/", status_code=302)

    # Normal login: find or create user
    result = await db.execute(select(User).where(User.datagsm_id == sub))
    user = result.scalars().first()

    if user is None:
        user = User(user_id=new_id("u_"), datagsm_id=sub, name=name, is_new=True)
        db.add(user)
        await db.flush()
    else:
        user.name = name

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
