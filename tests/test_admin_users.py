"""F-20 admin users: GET /admin/users, POST /admin/users/{user_id}/suspend and /unsuspend."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from app import moderation
from app.errors import ApiError
from app.models import Bot, Rag, User, new_id

T0 = datetime(2026, 1, 1)  # older than the signed-in admin, who is therefore always listed first
SUSPEND = "/admin/users/u_1/suspend"
UNSUSPEND = "/admin/users/u_1/unsuspend"
ENDPOINTS = [("GET", "/admin/users"), ("POST", SUSPEND), ("POST", UNSUSPEND)]
REASON = {"reason": "스팸"}


@pytest.fixture
def calls(monkeypatch) -> list[tuple]:
    """Arguments of every moderation call, without the DB session."""
    recorded: list[tuple] = []

    async def suspend(_db, admin, user_id, reason):
        recorded.append(("suspend", admin.user_id, user_id, reason))

    async def unsuspend(_db, admin, user_id):
        recorded.append(("unsuspend", admin.user_id, user_id))

    monkeypatch.setattr(moderation, "suspend_user", suspend)
    monkeypatch.setattr(moderation, "unsuspend_user", unsuspend)
    return recorded


async def _add_user(db, user_id: str, *, age_days: int = 0, **fields) -> User:
    fields = {"name": user_id, "created_at": T0 - timedelta(days=age_days)} | fields
    user = User(user_id=user_id, **fields)
    db.add(user)
    await db.commit()
    return user


async def _add_rag(db, user: User, *, bots: int) -> None:
    rag = Rag(rag_id=new_id("rag_"), user_id=user.user_id, embedding_mode="obot")
    db.add(rag)
    await db.flush()
    for i in range(bots):
        db.add(
            Bot(
                bot_id=new_id("bot_"),
                user_id=user.user_id,
                rag_id=rag.rag_id,
                name=f"b{i}",
                slug=f"b{i}",
            )
        )
    await db.commit()


async def _list(signed, **params) -> tuple[list[str], int]:
    res = await signed.client.get("/admin/users", params=params)
    assert res.status_code == 200
    body = res.json()
    return [u["user_id"] for u in body["items"]], body["total"]


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
async def test_anonymous_unauthorized(client, calls, method, path):
    res = await client.request(method, path, json=REASON)
    assert res.status_code == 401
    assert calls == []


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
async def test_non_admin_forbidden(user_client, calls, method, path):
    res = await user_client.client.request(method, path, json=REASON)
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "FORBIDDEN"
    assert calls == []


@pytest.mark.parametrize("path", [SUSPEND, UNSUSPEND])
@pytest.mark.parametrize("token", [None, "wrong"])
async def test_csrf_header_required(admin_client, calls, path, token):
    c = admin_client.client
    del c.headers["X-OBot-CSRF"]
    res = await c.post(path, json=REASON, headers={"X-OBot-CSRF": token} if token else {})
    assert res.status_code == 403
    assert calls == []


async def test_list_returns_exactly_the_spec_fields(db, admin_client):
    await _add_user(
        db,
        "u_1",
        github_login="lkw-k",
        name="이건우",
        avatar_url="https://example.com/a.png",
        github_access_token_enc="enc-access",  # noqa: S106
        github_refresh_token_enc="enc-refresh",  # noqa: S106
        suspended_at=T0,
        suspended_reason="스팸",
    )
    res = await admin_client.client.get("/admin/users", params={"q": "lkw-k"})
    assert res.json() == {
        "items": [
            {
                "user_id": "u_1",
                "login": "lkw-k",
                "name": "이건우",
                "avatar_url": "https://example.com/a.png",
                "role": "user",
                "bot_count": 0,
                "rag_count": 0,
                "created_at": "2026-01-01T00:00:00Z",
                "suspended_at": "2026-01-01T00:00:00Z",
                "suspended_reason": "스팸",
            }
        ],
        "total": 1,
    }


async def test_null_login_is_listed_and_found_by_name(db, admin_client):
    await _add_user(db, "u_1", name="신민기")
    assert await _list(admin_client) == ([admin_client.user.user_id, "u_1"], 2)
    res = await admin_client.client.get("/admin/users", params={"q": "민기"})
    [item] = res.json()["items"]
    assert (item["user_id"], item["login"]) == ("u_1", None)


@pytest.mark.parametrize(
    ("q", "found"),
    [
        ("lkw", ["u_1"]),
        ("건우", ["u_1"]),
        ("  lkw  ", ["u_1"]),
        ("%", ["u_2"]),
        ("_", ["u_3"]),
        ("nobody", []),
    ],
)
async def test_search(db, admin_client, q, found):
    await _add_user(db, "u_1", github_login="lkw-k", name="이건우")
    await _add_user(db, "u_2", name="100%")
    await _add_user(db, "u_3", name="a_b")
    assert await _list(admin_client, q=q) == (found, len(found))


async def test_status_filter(db, admin_client):
    await _add_user(db, "u_1", age_days=1)
    await _add_user(db, "u_2", age_days=2, suspended_at=T0, suspended_reason="스팸")
    admin_id = admin_client.user.user_id
    assert await _list(admin_client, status="all") == ([admin_id, "u_1", "u_2"], 3)
    assert await _list(admin_client, status="active") == ([admin_id, "u_1"], 2)
    assert await _list(admin_client, status="suspended") == (["u_2"], 1)
    assert await _list(admin_client, status="suspended", q="u_1") == ([], 0)


async def test_unknown_status_rejected(admin_client):
    res = await admin_client.client.get("/admin/users", params={"status": "banned"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_counts_with_several_bots_and_rags(db, admin_client):
    first = await _add_user(db, "u_1")
    await _add_rag(db, first, bots=2)
    await _add_rag(db, first, bots=1)
    await _add_rag(db, await _add_user(db, "u_2"), bots=0)

    items = (await admin_client.client.get("/admin/users")).json()["items"]
    assert {u["user_id"]: (u["bot_count"], u["rag_count"]) for u in items} == {
        admin_client.user.user_id: (0, 0),
        "u_1": (3, 2),
        "u_2": (0, 1),
    }


async def test_query_count_does_not_grow_with_users(db, admin_client):
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_):
        statements.append(statement)

    async def queries() -> int:
        statements.clear()
        await _list(admin_client)
        return len(statements)

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    before = await queries()
    for i in range(5):
        await _add_user(db, f"u_{i}")
    assert await queries() == before > 0


async def test_newest_first_with_tie_break_and_paging(db, admin_client):
    await _add_user(db, "u_old", age_days=9)
    await _add_user(db, "u_b", age_days=1)  # same time as u_a, inserted first
    await _add_user(db, "u_a", age_days=1)
    await _add_user(db, "u_new")

    admin_id = admin_client.user.user_id
    assert await _list(admin_client) == ([admin_id, "u_new", "u_a", "u_b", "u_old"], 5)
    assert await _list(admin_client, limit=2, offset=1) == (["u_new", "u_a"], 5)
    assert await _list(admin_client, limit=2, offset=3) == (["u_b", "u_old"], 5)
    assert await _list(admin_client, offset=5) == ([], 5)


async def test_suspend_passes_trimmed_reason(admin_client, calls):
    res = await admin_client.client.post(SUSPEND, json={"reason": "  스팸 발송 \n"})
    assert (res.status_code, res.content) == (204, b"")
    assert calls == [("suspend", admin_client.user.user_id, "u_1", "스팸 발송")]


async def test_unsuspend(admin_client, calls):
    res = await admin_client.client.post(UNSUSPEND)
    assert (res.status_code, res.content) == (204, b"")
    assert calls == [("unsuspend", admin_client.user.user_id, "u_1")]


@pytest.mark.parametrize("body", [{}, {"reason": ""}, {"reason": " \n "}, {"reason": "x" * 256}])
async def test_invalid_reason_rejected(admin_client, calls, body):
    res = await admin_client.client.post(SUSPEND, json=body)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert calls == []


async def test_reason_of_255_characters_accepted(admin_client, calls):
    res = await admin_client.client.post(SUSPEND, json={"reason": "가" * 255})
    assert res.status_code == 204
    assert calls[0][-1] == "가" * 255


@pytest.mark.parametrize(
    ("path", "name"), [(SUSPEND, "suspend_user"), (UNSUSPEND, "unsuspend_user")]
)
@pytest.mark.parametrize(("status", "code"), [(404, "NOT_FOUND"), (409, "CONFLICT")])
async def test_moderation_error_reaches_the_client(
    admin_client, monkeypatch, path, name, status, code
):
    async def fail(*_args):
        raise ApiError(status, code, "안 돼요")

    monkeypatch.setattr(moderation, name, fail)
    res = await admin_client.client.post(path, json=REASON)
    assert res.status_code == status
    assert res.json() == {"error": {"code": code, "message": "안 돼요"}}


@pytest.mark.parametrize(
    "params", [{"offset": 10**30}, {"offset": -1}, {"limit": 0}, {"limit": 101}]
)
async def test_out_of_range_paging_rejected(admin_client, params):
    res = await admin_client.client.get("/admin/users", params=params)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
