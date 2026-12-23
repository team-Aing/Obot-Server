from datetime import timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import update

from app.auth import current_user, hash_token, require_admin, require_csrf
from app.db import get_session
from app.errors import ApiError
from app.models import User, UserSession, utcnow
from tests.conftest import make_user, sign_in

probe = APIRouter()


@probe.get("/_me")
async def me(user: User = Depends(current_user)) -> dict:
    return {"user_id": user.user_id}


@probe.post("/_write", dependencies=[Depends(require_csrf)])
async def write(user: User = Depends(current_user)) -> dict:
    return {"ok": True}


@probe.get("/_admin")
async def admin(user: User = Depends(require_admin)) -> dict:
    return {"ok": True}


@probe.get("/_boom")
async def boom() -> dict:
    raise ApiError(409, "SLUG_CONFLICT", "이미 있는 슬러그예요", suggested_slug="products-2")


def _mount(app):
    app.include_router(probe)


async def test_health_ok(client):
    res = await client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "db": "ok"}


async def test_health_503_when_db_down(app, client):
    class DeadSession:
        async def execute(self, *_):
            raise OSError("connection refused")

    async def dead():
        yield DeadSession()

    app.dependency_overrides[get_session] = dead
    res = await client.get("/health")
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


async def test_no_session_is_401(app, client):
    _mount(app)
    res = await client.get("/_me")
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "UNAUTHORIZED"


async def test_valid_session_resolves_user(app, user_client):
    _mount(app)
    res = await user_client.client.get("/_me")
    assert res.status_code == 200
    assert res.json() == {"user_id": user_client.user.user_id}


async def test_expired_session_is_401(app, db, user_client):
    _mount(app)
    await db.execute(update(UserSession).values(expires_at=utcnow() - timedelta(seconds=1)))
    await db.commit()
    assert (await user_client.client.get("/_me")).status_code == 401


async def test_session_stores_only_token_hash(db, client):
    user = await make_user(db)
    signed = await sign_in(db, client, user)
    raw = signed.client.cookies.get("obot_session")
    assert await db.get(UserSession, raw) is None
    assert await db.get(UserSession, hash_token(raw)) is not None


async def test_state_change_needs_csrf(app, user_client):
    _mount(app)
    c = user_client.client
    assert (await c.post("/_write")).status_code == 200
    c.headers["X-OBot-CSRF"] = "wrong"
    res = await c.post("/_write")
    assert res.status_code == 403
    del c.headers["X-OBot-CSRF"]
    assert (await c.post("/_write")).status_code == 403


async def test_admin_only(app, db, client):
    _mount(app)
    signed = await sign_in(db, client, await make_user(db, login="bob"))
    res = await signed.client.get("/_admin")
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"


async def test_admin_allowed(app, admin_client):
    _mount(app)
    assert (await admin_client.client.get("/_admin")).status_code == 200


async def test_error_body_shape(app, client):
    _mount(app)
    res = await client.get("/_boom")
    assert res.status_code == 409
    assert res.json() == {
        "error": {
            "code": "SLUG_CONFLICT",
            "message": "이미 있는 슬러그예요",
            "suggested_slug": "products-2",
        }
    }


async def test_unknown_route_uses_error_body(client):
    res = await client.get("/nope")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"


async def test_wrong_method_uses_error_body(client):
    res = await client.get("/auth/logout")  # logout is POST-only
    assert res.status_code == 405
    assert res.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


async def test_owned_rag_and_bot_are_404_for_other_users(db):
    from app.auth import get_owned_bot, get_owned_rag
    from app.models import Bot, Rag, new_id

    owner = await make_user(db, login="owner")
    other = await make_user(db, login="other")
    rag = Rag(rag_id=new_id("rag_"), user_id=owner.user_id, embedding_mode="obot")
    db.add(rag)
    await db.flush()
    bot = Bot(bot_id=new_id("bot_"), user_id=owner.user_id, rag_id=rag.rag_id, name="b", slug="b")
    db.add(bot)
    await db.flush()

    assert (await get_owned_rag(db, rag.rag_id, owner)) is rag
    assert (await get_owned_bot(db, bot.bot_id, owner)) is bot
    for call in (
        get_owned_rag(db, rag.rag_id, other),
        get_owned_rag(db, "rag_missing", owner),
        get_owned_bot(db, bot.bot_id, other),
    ):
        try:
            await call
        except ApiError as e:
            assert (e.status, e.code) == (404, "NOT_FOUND")
        else:
            raise AssertionError("expected 404")


def test_utc_datetime_serializes_with_z():
    from datetime import UTC, datetime, timedelta, timezone

    from pydantic import BaseModel

    from app.schemas import UtcDatetime

    class M(BaseModel):
        at: UtcDatetime

    naive = datetime(2026, 12, 10, 7, 0, 0, 123456)
    assert M(at=naive).model_dump(mode="json") == {"at": "2026-12-10T07:00:00Z"}
    kst = datetime(2026, 12, 10, 16, 0, tzinfo=timezone(timedelta(hours=9)))
    assert M(at=kst).model_dump(mode="json") == {"at": "2026-12-10T07:00:00Z"}
    assert (
        M(at=datetime(2026, 1, 1, tzinfo=UTC)).model_dump_json() == '{"at":"2026-01-01T00:00:00Z"}'
    )


async def test_unhandled_error_hides_details(app):
    import httpx

    @app.get("/_crash")
    async def crash() -> dict:
        raise RuntimeError("secret internals")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        res = await c.get("/_crash")
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "secret" not in res.text


def test_missing_database_url_fails_fast(monkeypatch):
    import pytest

    from app.config import get_settings, require_database_url

    monkeypatch.delenv("DATABASE_URL", raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="DATABASE_URL"):
            require_database_url()
    finally:
        get_settings.cache_clear()
