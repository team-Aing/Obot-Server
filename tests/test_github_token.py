"""GitHub user token storage and renewal (spec §4.2)."""

from datetime import timedelta

import httpx
import pytest

from app import github_client, github_token, keys
from app.errors import GitHubUnreachable
from app.models import utcnow
from tests.conftest import make_user

NEW = {"access_token": "ghu_new", "refresh_token": "ghr_new", "expires_in": 28800}


@pytest.fixture
def github(monkeypatch):
    """Fake token endpoint: set `reply`; every refresh token it was sent lands in `sent`."""

    class _Fake:
        reply: httpx.Response | Exception = httpx.Response(200, json=NEW)
        sent: list[str] = []

    fake = _Fake()
    fake.sent = []

    async def _send(_method, _url, **kw):
        fake.sent.append(kw["json"]["refresh_token"])
        if isinstance(fake.reply, Exception):
            raise fake.reply
        return fake.reply

    monkeypatch.setattr(github_client, "_send", _send)
    return fake


async def _user(db, *, expires_in: int | None):
    user = await make_user(db)
    token = {"access_token": "ghu_old"}
    if expires_in is not None:
        token |= {"refresh_token": "ghr_old", "expires_in": 28800}
    github_token.store(user, token)
    if expires_in is not None:
        user.github_token_expires_at = utcnow() + timedelta(seconds=expires_in)
    await db.commit()
    return user


def _access(user) -> str:
    return keys.decrypt_value(user.github_access_token_enc)


async def test_expired_token_is_renewed_and_both_tokens_are_replaced(db, github):
    user = await _user(db, expires_in=-10)
    await github_token.ensure_fresh(db, user)
    await db.refresh(user)
    assert _access(user) == "ghu_new"
    assert keys.decrypt_value(user.github_refresh_token_enc) == "ghr_new"
    assert user.github_token_expires_at > utcnow() + timedelta(hours=7)
    await github_token.ensure_fresh(db, user)
    assert github.sent == ["ghr_old"]  # the renewed token is not renewed again


@pytest.mark.parametrize("expires_in", [3600, None])
async def test_valid_or_non_expiring_token_is_left_alone(db, github, expires_in):
    user = await _user(db, expires_in=expires_in)
    await github_token.ensure_fresh(db, user)
    assert _access(user) == "ghu_old"
    assert github.sent == []


async def test_dead_refresh_token_is_dropped_so_the_user_is_asked_to_log_in(db, github):
    github.reply = httpx.Response(200, json={"error": "bad_refresh_token"})
    user = await _user(db, expires_in=-10)
    await github_token.ensure_fresh(db, user)
    await github_token.ensure_fresh(db, user)
    assert github.sent == ["ghr_old"]
    assert _access(user) == "ghu_old"


@pytest.mark.parametrize(
    "reply",
    [
        GitHubUnreachable(),
        httpx.Response(503, text="down"),
        httpx.Response(200, json={"error": "incorrect_client_credentials"}),
    ],
)
async def test_a_github_problem_keeps_the_refresh_token(db, github, reply):
    github.reply = reply
    user = await _user(db, expires_in=-10)
    await github_token.ensure_fresh(db, user)  # does not raise: endpoints keep working
    await db.refresh(user)
    assert _access(user) == "ghu_old"
    assert keys.decrypt_value(user.github_refresh_token_enc) == "ghr_old"


async def test_renewal_sees_a_token_another_request_already_renewed(db, sessionmaker, github):
    user = await _user(db, expires_in=-10)
    async with sessionmaker() as other:
        await github_token.ensure_fresh(other, await other.get(type(user), user.user_id))
    await github_token.ensure_fresh(db, user)  # stale in memory, renewed in the DB
    assert github.sent == ["ghr_old"]
    assert _access(user) == "ghu_new"


async def test_port_is_built_with_the_renewed_token(db, github, monkeypatch):
    from app.config import get_settings
    from app.github_port import get_github

    monkeypatch.setenv("GITHUB_APP_ID", "1")
    get_settings.cache_clear()
    try:
        port = await get_github(user=await _user(db, expires_in=-10), db=db)
    finally:
        get_settings.cache_clear()
    assert port._token == NEW["access_token"]


async def test_login_callback_stores_the_refresh_token(app, client, db):
    from sqlalchemy import select

    from app.models import User
    from app.oauth_state import create_state
    from app.routers.auth import get_github_http

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user":
            return httpx.Response(200, json={"id": 7, "login": "gh"})
        return httpx.Response(200, json=NEW)

    async def _http():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as c:
            yield c

    app.dependency_overrides[get_github_http] = _http
    state = await create_state(db, "github")
    await db.commit()
    r = await client.get(f"/auth/github/callback?code=c&state={state}", follow_redirects=False)
    assert r.status_code == 302
    user = await db.scalar(select(User).where(User.github_id == 7))
    assert keys.decrypt_value(user.github_refresh_token_enc) == "ghr_new"
    assert user.github_token_expires_at > utcnow()
