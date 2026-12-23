"""Tests for GitHub OAuth login/callback, POST /auth/logout, GET /users/me (spec §4.2, F-02)."""

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import User, new_id, utcnow
from app.oauth_state import create_state
from tests.conftest import make_user, sign_in


class _GitHubTransport(httpx.AsyncBaseTransport):
    """Fake GitHub API — no network required (§11)."""

    def __init__(self, *, github_id: int = 12345, login: str = "gh_user", name: str = "GH User"):
        self.github_id = github_id
        self.login = login
        self.name = name

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if host == "github.com" and path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "ghu_test", "token_type": "bearer"})
        if host == "api.github.com" and path == "/user":
            return httpx.Response(
                200,
                json={
                    "id": self.github_id,
                    "login": self.login,
                    "name": self.name,
                    "avatar_url": None,
                },
            )
        return httpx.Response(404)


def _gh_dep(*, github_id: int = 12345, login: str = "gh_user", name: str = "GH User"):
    """Return a FastAPI dependency override for get_github_http."""

    async def _inner():
        async with httpx.AsyncClient(
            transport=_GitHubTransport(github_id=github_id, login=login, name=name)
        ) as client:
            yield client

    return _inner


@pytest.fixture(autouse=True)
def github_settings(monkeypatch):
    monkeypatch.setenv("GITHUB_CLIENT_ID", "test_cid")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "test_csecret")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def gh_app(app):
    from app.routers.auth import get_github_http

    app.dependency_overrides[get_github_http] = _gh_dep()
    return app


@pytest.fixture
async def gh_client(gh_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gh_app), base_url="http://test"
    ) as c:
        yield c


# ── Login ──────────────────────────────────────────────────────────────────────


async def test_login_redirects_to_github(gh_client):
    r = await gh_client.get("/auth/github/login", follow_redirects=False)
    assert r.status_code == 302
    assert "github.com/login/oauth/authorize" in r.headers["location"]
    assert "client_id=test_cid" in r.headers["location"]


async def test_login_location_includes_state(gh_client):
    r = await gh_client.get("/auth/github/login", follow_redirects=False)
    assert "state=" in r.headers["location"]


async def test_login_valid_next_accepted(gh_client):
    r = await gh_client.get("/auth/github/login?next=/dashboard", follow_redirects=False)
    assert r.status_code == 302


async def test_login_invalid_next_is_400(gh_client):
    r = await gh_client.get("/auth/github/login?next=//evil.com", follow_redirects=False)
    assert r.status_code == 400


async def test_login_backslash_next_is_400(gh_client):
    r = await gh_client.get("/auth/github/login?next=/\\evil.com", follow_redirects=False)
    assert r.status_code == 400


async def test_login_root_next_accepted(gh_client):
    r = await gh_client.get("/auth/github/login?next=/", follow_redirects=False)
    assert r.status_code == 302


# ── Callback ───────────────────────────────────────────────────────────────────


async def test_callback_invalid_state_is_400(gh_client):
    r = await gh_client.get("/auth/github/callback?code=abc&state=bogus", follow_redirects=False)
    assert r.status_code == 400


async def test_callback_github_error_is_502(app, db: AsyncSession):
    """GitHub returns no access_token (e.g. bad_verification_code) → 502."""

    class _FailTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"error": "bad_verification_code"})

    async def _fail_dep():
        async with httpx.AsyncClient(transport=_FailTransport()) as client:
            yield client

    from app.routers.auth import get_github_http

    app.dependency_overrides[get_github_http] = _fail_dep
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        raw = await create_state(db, "github")
        await db.commit()
        r = await c.get(f"/auth/github/callback?code=bad&state={raw}", follow_redirects=False)
    assert r.status_code == 502


async def test_callback_new_user_redirects_to_welcome(gh_client, db: AsyncSession):
    raw = await create_state(db, "github")
    await db.commit()
    r = await gh_client.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
    assert r.status_code == 302
    assert "/welcome" in r.headers["location"]


async def test_callback_new_user_is_new_true(gh_client, db: AsyncSession):
    raw = await create_state(db, "github")
    await db.commit()
    await gh_client.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
    result = await db.execute(select(User).where(User.github_id == 12345))
    user = result.scalars().first()
    assert user is not None and user.is_new is True


async def test_callback_sets_session_cookie(gh_client, db: AsyncSession):
    raw = await create_state(db, "github")
    await db.commit()
    r = await gh_client.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
    assert get_settings().session_cookie in r.cookies


async def test_callback_returning_user_redirects_to_root(gh_client, db: AsyncSession):
    user = User(
        user_id=new_id("u_"), github_id=12345, github_login="gh_user", name="GH User", is_new=True
    )
    db.add(user)
    raw = await create_state(db, "github")
    await db.commit()
    r = await gh_client.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
    assert r.status_code == 302
    assert "/welcome" not in r.headers["location"]
    await db.refresh(user)
    assert user.is_new is False


async def test_callback_uses_next_url(gh_client, db: AsyncSession):
    raw = await create_state(db, "github", next_url="/my-page")
    await db.commit()
    r = await gh_client.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
    assert r.status_code == 302
    assert "/my-page" in r.headers["location"]


async def test_callback_admin_login_sets_role(app, db: AsyncSession, monkeypatch):
    monkeypatch.setenv("ADMIN_GITHUB_LOGINS", "admin_gh")
    get_settings.cache_clear()
    from app.routers.auth import get_github_http

    app.dependency_overrides[get_github_http] = _gh_dep(
        github_id=99, login="admin_gh", name="Admin"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        raw = await create_state(db, "github")
        await db.commit()
        await c.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
    result = await db.execute(select(User).where(User.github_id == 99))
    user = result.scalars().first()
    assert user is not None and user.role == "admin"


async def test_callback_link_mode_updates_github_identity(app, db: AsyncSession):
    """Already-signed-in user re-links GitHub (AC5 identity-link flow)."""
    from app.routers.auth import get_github_http

    app.dependency_overrides[get_github_http] = _gh_dep(github_id=55555, login="new_gh")
    existing = User(user_id=new_id("u_"), github_id=11111, github_login="old_gh", name="Old User")
    db.add(existing)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        await sign_in(db, c, existing)
        raw = await create_state(db, "github", user_id=existing.user_id)
        await db.commit()
        r = await c.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
    assert r.status_code == 302
    await db.refresh(existing)
    assert existing.github_id == 55555


async def test_callback_duplicate_link_is_409(app, db: AsyncSession):
    """GitHub id already owned by another user → 409."""
    from app.routers.auth import get_github_http

    app.dependency_overrides[get_github_http] = _gh_dep(github_id=12345, login="gh_user")
    user_a = User(user_id=new_id("u_"), github_id=12345, github_login="gh_user", name="A")
    user_b = User(user_id=new_id("u_"), github_id=99999, github_login="user_b", name="B")
    db.add_all([user_a, user_b])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        await sign_in(db, c, user_b)
        raw = await create_state(db, "github", user_id=user_b.user_id)
        await db.commit()
        r = await c.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
    assert r.status_code == 409


@pytest.mark.parametrize("taken", [False, True])
async def test_suspended_user_cannot_link_another_identity(gh_client, db: AsyncSession, taken):
    """F-20: moving to another GitHub id would free the suspended one for a new account."""
    user = await make_user(db)
    user.suspended_at, user.suspended_reason = utcnow(), "spam"
    if taken:
        db.add(User(user_id=new_id("u_"), github_id=12345, github_login="gh_user", name="B"))
    before = (user.github_id, user.github_login, user.github_access_token_enc)
    raw = await create_state(db, "github", user_id=user.user_id)
    await db.commit()
    r = await gh_client.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
    assert r.status_code == 403
    assert r.json()["error"] == {"code": "ACCOUNT_SUSPENDED", "message": "spam"}
    await db.refresh(user)
    assert (user.github_id, user.github_login, user.github_access_token_enc) == before


@pytest.mark.parametrize("link", [True, False])
async def test_suspended_user_can_log_in_with_same_identity(gh_client, db: AsyncSession, link):
    """F-20: login still works, so the web UI can show the reason."""
    user = await make_user(db)
    user.github_id = 12345
    user.suspended_at, user.suspended_reason = utcnow(), "spam"
    if link:
        await sign_in(db, gh_client, user)
    raw = await create_state(db, "github", user_id=user.user_id if link else None)
    await db.commit()
    r = await gh_client.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
    assert r.status_code == 302
    gh_client.base_url = "https://test"  # the login cookie is Secure
    me = await gh_client.get("/users/me")
    assert me.status_code == 403
    assert me.json()["error"] == {"code": "ACCOUNT_SUSPENDED", "message": "spam"}


@pytest.mark.parametrize("own", [False, True])
async def test_login_from_a_suspended_session_follows_the_github_account(
    gh_client, db: AsyncSession, own
):
    """F-20: the chosen GitHub account decides, not the suspended session left in the browser."""
    user = await make_user(db)
    if own:
        user.github_id = 12345
    old_id = user.github_id
    user.suspended_at, user.suspended_reason = utcnow(), "spam"
    gh_client.base_url = "https://test"  # the login cookie is Secure
    await sign_in(db, gh_client, user)

    r = await gh_client.get("/auth/github/login", follow_redirects=False)
    query = parse_qs(urlsplit(r.headers["location"]).query)
    assert query["prompt"] == ["select_account"]
    state = query["state"][0]
    gh_client.cookies.clear()  # the browser replaces the old cookie; httpx would keep both
    r = await gh_client.get(f"/auth/github/callback?code=abc&state={state}", follow_redirects=False)
    assert r.status_code == 302

    me = await gh_client.get("/users/me")
    if own:
        assert me.json()["error"] == {"code": "ACCOUNT_SUSPENDED", "message": "spam"}
    else:
        assert me.status_code == 200
        assert me.json()["user_id"] != user.user_id
    await db.refresh(user)
    assert user.github_id == old_id
    assert user.suspended_at is not None


async def test_login_while_signed_in_still_links(gh_client, db: AsyncSession):
    """F-02: only a suspended session starts a plain login."""
    user = await make_user(db)
    gh_client.base_url = "https://test"  # the login cookie is Secure
    await sign_in(db, gh_client, user)
    r = await gh_client.get("/auth/github/login", follow_redirects=False)
    query = parse_qs(urlsplit(r.headers["location"]).query)
    assert "prompt" not in query
    url = f"/auth/github/callback?code=abc&state={query['state'][0]}"
    assert (await gh_client.get(url, follow_redirects=False)).status_code == 302
    await db.refresh(user)
    assert user.github_id == 12345


# ── Logout ─────────────────────────────────────────────────────────────────────


async def test_logout_returns_204(user_client):
    r = await user_client.client.post("/auth/logout")
    assert r.status_code == 204


async def test_logout_requires_session(client):
    r = await client.post("/auth/logout")
    assert r.status_code == 401


async def test_logout_requires_csrf(app, db: AsyncSession):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        user = await make_user(db)
        from app.auth import create_session

        token = await create_session(db, user)
        await db.commit()
        c.cookies.set(get_settings().session_cookie, token)
        r = await c.post("/auth/logout")  # no X-OBot-CSRF header
    assert r.status_code == 403


async def test_logout_invalidates_session(user_client):
    await user_client.client.post("/auth/logout")
    r = await user_client.client.get("/users/me")
    assert r.status_code == 401


# ── /users/me ──────────────────────────────────────────────────────────────────


async def test_me_requires_session(client):
    r = await client.get("/users/me")
    assert r.status_code == 401


async def test_me_returns_expected_fields(user_client):
    r = await user_client.client.get("/users/me")
    assert r.status_code == 200
    body = r.json()
    for field_name in (
        "user_id",
        "name",
        "role",
        "is_new",
        "github_login",
        "github_connected",
        "csrf_token",
    ):
        assert field_name in body, f"missing field: {field_name}"


async def test_me_github_connected_true_for_github_user(user_client):
    r = await user_client.client.get("/users/me")
    body = r.json()
    assert body["github_connected"] is True


class _BrokenGitHub(httpx.AsyncBaseTransport):
    def __init__(self, failure: str):
        self.failure = failure

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            if self.failure == "network":
                raise httpx.ConnectError("down", request=request)
            if self.failure == "html":
                return httpx.Response(200, content=b"<html>maintenance</html>")
            return httpx.Response(200, json={"access_token": "ghu_test"})
        if self.failure == "profile":
            return httpx.Response(200, json={"message": "no id here"})
        return httpx.Response(200, json=["not", "an", "object"])


@pytest.mark.parametrize("failure", ["network", "html", "profile", "list"])
async def test_callback_bad_github_reply_is_502_not_500(app, db: AsyncSession, failure):
    from app.routers.auth import get_github_http

    async def dep():
        async with httpx.AsyncClient(transport=_BrokenGitHub(failure)) as client:
            yield client

    app.dependency_overrides[get_github_http] = dep
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        raw = await create_state(db, "github")
        await db.commit()
        r = await c.get(f"/auth/github/callback?code=x&state={raw}", follow_redirects=False)
    assert r.status_code == 502 and r.json()["error"]["code"] == "GITHUB_ERROR"


async def test_admin_removed_from_env_loses_role_on_next_login(app, db: AsyncSession, monkeypatch):
    from app.routers.auth import get_github_http

    app.dependency_overrides[get_github_http] = _gh_dep(github_id=99, login="admin_gh")

    async def login():
        get_settings.cache_clear()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as c:
            raw = await create_state(db, "github")
            await db.commit()
            await c.get(f"/auth/github/callback?code=abc&state={raw}", follow_redirects=False)
        user = (await db.execute(select(User).where(User.github_id == 99))).scalars().first()
        await db.refresh(user)
        return user.role

    monkeypatch.setenv("ADMIN_GITHUB_LOGINS", "admin_gh")
    assert await login() == "admin"
    monkeypatch.setenv("ADMIN_GITHUB_LOGINS", "")
    assert await login() == "user"
