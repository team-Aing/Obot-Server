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
