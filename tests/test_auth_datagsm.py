"""Tests for DataGSM OAuth login/callback (spec §4.2, F-02)."""

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import User, new_id
from app.oauth_state import create_state
from tests.conftest import make_user, sign_in


class _DataGSMTransport(httpx.AsyncBaseTransport):
    """Fake DataGSM API — no network required (§11)."""

    def __init__(self, *, sub: str = "user@school.kr", name: str = "DG User"):
        self.sub = sub
        self.name = name

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if host == "oauth.authorization.datagsm.kr" and path == "/v1/oauth/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "dgsm_test_token",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
            )
        if host == "oauth.resource.datagsm.kr" and path == "/userinfo":
            return httpx.Response(
                200,
                json={
                    "sub": self.sub,
                    "id": 999,
                    "email": self.sub,
                    "student": {"name": self.name},
                    "teacher": None,
                },
            )
        return httpx.Response(404)


def _dgsm_dep(*, sub: str = "user@school.kr", name: str = "DG User"):
    async def _inner():
        async with httpx.AsyncClient(transport=_DataGSMTransport(sub=sub, name=name)) as client:
            yield client

    return _inner


@pytest.fixture(autouse=True)
def datagsm_settings(monkeypatch):
    monkeypatch.setenv("DATAGSM_CLIENT_ID", "test_dgsm_cid")
    monkeypatch.setenv("DATAGSM_CLIENT_SECRET", "test_dgsm_csecret")
    monkeypatch.setenv(
        "DATAGSM_AUTH_URL",
        "https://oauth.authorization.datagsm.kr/v1/oauth/authorize",
    )
    monkeypatch.setenv(
        "DATAGSM_TOKEN_URL",
        "https://oauth.authorization.datagsm.kr/v1/oauth/token",
    )
    monkeypatch.setenv("DATAGSM_USERINFO_URL", "https://oauth.resource.datagsm.kr/userinfo")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def dgsm_app(app):
    from app.routers.auth import get_datagsm_http

    app.dependency_overrides[get_datagsm_http] = _dgsm_dep()
    return app


@pytest.fixture
async def dgsm_client(dgsm_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=dgsm_app), base_url="http://test"
    ) as c:
        yield c


# ── Login ──────────────────────────────────────────────────────────────────────


async def test_datagsm_login_redirects_to_datagsm(dgsm_client):
    r = await dgsm_client.get("/auth/datagsm/login", follow_redirects=False)
    assert r.status_code == 302
    assert "oauth.authorization.datagsm.kr" in r.headers["location"]


async def test_datagsm_login_includes_state(dgsm_client):
    r = await dgsm_client.get("/auth/datagsm/login", follow_redirects=False)
    assert "state=" in r.headers["location"]


async def test_datagsm_login_includes_code_challenge(dgsm_client):
    r = await dgsm_client.get("/auth/datagsm/login", follow_redirects=False)
    assert "code_challenge=" in r.headers["location"]
    assert "code_challenge_method=S256" in r.headers["location"]


async def test_datagsm_login_includes_correct_scopes(dgsm_client):
    r = await dgsm_client.get("/auth/datagsm/login", follow_redirects=False)
    loc = r.headers["location"]
    assert "datagsm%3Aaccount_read" in loc
    assert "datagsm%3Astudent_read" in loc


async def test_datagsm_login_valid_next_accepted(dgsm_client):
    r = await dgsm_client.get("/auth/datagsm/login?next=/dashboard", follow_redirects=False)
    assert r.status_code == 302


async def test_datagsm_login_invalid_next_is_400(dgsm_client):
    r = await dgsm_client.get("/auth/datagsm/login?next=//evil.com", follow_redirects=False)
    assert r.status_code == 400


async def test_datagsm_login_backslash_next_is_400(dgsm_client):
    r = await dgsm_client.get("/auth/datagsm/login?next=/\\evil.com", follow_redirects=False)
    assert r.status_code == 400


# ── Callback ───────────────────────────────────────────────────────────────────


async def test_datagsm_callback_error_param_is_400(dgsm_client):
    r = await dgsm_client.get(
        "/auth/datagsm/callback?error=access_denied&state=anything", follow_redirects=False
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "DATAGSM_ERROR"


async def test_datagsm_callback_invalid_state_is_400(dgsm_client):
    r = await dgsm_client.get("/auth/datagsm/callback?code=abc&state=bogus", follow_redirects=False)
    assert r.status_code == 400


async def test_datagsm_callback_new_user_redirects_to_welcome(dgsm_client, db: AsyncSession):
    raw = await create_state(db, "datagsm")
    await db.commit()
    r = await dgsm_client.get(
        f"/auth/datagsm/callback?code=abc&state={raw}", follow_redirects=False
    )
    assert r.status_code == 302
    assert "/welcome" in r.headers["location"]


async def test_datagsm_callback_new_user_is_new_true(dgsm_client, db: AsyncSession):
    raw = await create_state(db, "datagsm")
    await db.commit()
    await dgsm_client.get(f"/auth/datagsm/callback?code=abc&state={raw}", follow_redirects=False)
    result = await db.execute(select(User).where(User.datagsm_id == "user@school.kr"))
    user = result.scalars().first()
    assert user is not None and user.is_new is True


async def test_datagsm_callback_sets_session_cookie(dgsm_client, db: AsyncSession):
    raw = await create_state(db, "datagsm")
    await db.commit()
    r = await dgsm_client.get(
        f"/auth/datagsm/callback?code=abc&state={raw}", follow_redirects=False
    )
    assert get_settings().session_cookie in r.cookies


async def test_datagsm_callback_returning_user_redirects_to_root(dgsm_client, db: AsyncSession):
    user = User(user_id=new_id("u_"), datagsm_id="user@school.kr", name="DG User", is_new=True)
    db.add(user)
    raw = await create_state(db, "datagsm")
    await db.commit()
    r = await dgsm_client.get(
        f"/auth/datagsm/callback?code=abc&state={raw}", follow_redirects=False
    )
    assert r.status_code == 302
    assert "/welcome" not in r.headers["location"]
    await db.refresh(user)
    assert user.is_new is False


async def test_datagsm_callback_uses_next_url(dgsm_client, db: AsyncSession):
    raw = await create_state(db, "datagsm", next_url="/my-page")
    await db.commit()
    r = await dgsm_client.get(
        f"/auth/datagsm/callback?code=abc&state={raw}", follow_redirects=False
    )
    assert r.status_code == 302
    assert "/my-page" in r.headers["location"]


async def test_datagsm_callback_link_mode_adds_datagsm_identity(app, db: AsyncSession):
    """Signed-in GitHub user links DataGSM identity (AC5 identity-link flow)."""
    from app.routers.auth import get_datagsm_http

    app.dependency_overrides[get_datagsm_http] = _dgsm_dep(sub="new@school.kr", name="New")
    existing = await make_user(db)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        await sign_in(db, c, existing)
        raw = await create_state(db, "datagsm", user_id=existing.user_id)
        await db.commit()
        r = await c.get(f"/auth/datagsm/callback?code=abc&state={raw}", follow_redirects=False)
    assert r.status_code == 302
    await db.refresh(existing)
    assert existing.datagsm_id == "new@school.kr"


async def test_datagsm_callback_duplicate_link_is_409(app, db: AsyncSession):
    """DataGSM sub already owned by another user → 409."""
    from app.routers.auth import get_datagsm_http

    app.dependency_overrides[get_datagsm_http] = _dgsm_dep(sub="taken@school.kr")
    user_a = User(user_id=new_id("u_"), datagsm_id="taken@school.kr", name="A")
    user_b = await make_user(db, login="bob")
    db.add(user_a)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        await sign_in(db, c, user_b)
        raw = await create_state(db, "datagsm", user_id=user_b.user_id)
        await db.commit()
        r = await c.get(f"/auth/datagsm/callback?code=abc&state={raw}", follow_redirects=False)
    assert r.status_code == 409


async def test_datagsm_callback_error_is_502(app, db: AsyncSession):
    """DataGSM token exchange fails → 502."""

    class _FailTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"error": "invalid_grant"})

    async def _fail_dep():
        async with httpx.AsyncClient(transport=_FailTransport()) as client:
            yield client

    from app.routers.auth import get_datagsm_http

    app.dependency_overrides[get_datagsm_http] = _fail_dep
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        raw = await create_state(db, "datagsm")
        await db.commit()
        r = await c.get(f"/auth/datagsm/callback?code=bad&state={raw}", follow_redirects=False)
    assert r.status_code == 502


@pytest.mark.parametrize("failure", ["network", "html"])
async def test_datagsm_callback_unreachable_or_html_is_502(app, db: AsyncSession, failure):
    class _Broken(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if failure == "network":
                raise httpx.ConnectError("down", request=request)
            return httpx.Response(200, content=b"<html>maintenance</html>")

    async def dep():
        async with httpx.AsyncClient(transport=_Broken()) as client:
            yield client

    from app.routers.auth import get_datagsm_http

    app.dependency_overrides[get_datagsm_http] = dep
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        raw = await create_state(db, "datagsm")
        await db.commit()
        r = await c.get(f"/auth/datagsm/callback?code=x&state={raw}", follow_redirects=False)
    assert r.status_code == 502 and r.json()["error"]["code"] == "DATAGSM_ERROR"
