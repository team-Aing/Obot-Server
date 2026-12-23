"""F-20 failure log: GET /admin/failures; non-admin → 403."""

from datetime import datetime, timedelta

import pytest

from app.models import FailureLog, User, new_id
from tests.conftest import make_user

AT = datetime(2026, 12, 10, 7)


async def _fail(db, user, failure_id="fail_1", *, minutes=0, **kw) -> None:
    fields = {"kind": "upload", "target": "notes.json", "code": "INVALID_FILE", "message": "msg"}
    at = AT + timedelta(minutes=minutes)
    db.add(FailureLog(failure_id=failure_id, user_id=user.user_id, created_at=at, **fields | kw))
    await db.commit()


async def _ids(admin_client, **params) -> list[str]:
    res = await admin_client.client.get("/admin/failures", params=params)
    assert res.status_code == 200, res.text
    body = res.json()
    ids = [i["failure_id"] for i in body["items"]]
    assert body["total"] == len(ids)
    return ids


async def test_anonymous_401(client):
    assert (await client.get("/admin/failures")).status_code == 401


async def test_non_admin_403(user_client):
    res = await user_client.client.get("/admin/failures")
    assert res.status_code == 403 and res.json()["error"]["code"] == "FORBIDDEN"


async def test_response_fields(db, admin_client):
    await _fail(db, await make_user(db, login="lkw-k"), message="JSON 형식이 올바르지 않아요")
    res = await admin_client.client.get("/admin/failures")
    assert res.json() == {
        "items": [
            {
                "failure_id": "fail_1",
                "kind": "upload",
                "user": "lkw-k",
                "target": "notes.json",
                "code": "INVALID_FILE",
                "message": "JSON 형식이 올바르지 않아요",
                "created_at": "2026-12-10T07:00:00Z",
            }
        ],
        "total": 1,
    }


async def test_kind_filter(db, admin_client):
    for kind in ("upload", "embedding", "pull_request"):
        await _fail(db, admin_client.user, kind, kind=kind)
    for kind in ("upload", "embedding", "pull_request"):
        assert await _ids(admin_client, kind=kind) == [kind]
    assert len(await _ids(admin_client, kind="all")) == 3


@pytest.mark.parametrize("params", [{"kind": "other"}, {"limit": 0}, {"limit": 101}])
async def test_bad_parameter_400(admin_client, params):
    res = await admin_client.client.get("/admin/failures", params=params)
    assert res.status_code == 400 and res.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_search_each_column(db, admin_client):
    named = User(user_id=new_id("u_"), name="신민기")  # no github_login
    db.add(named)
    await db.flush()
    await _fail(db, named, "by_name")
    await _fail(db, await make_user(db, login="lkw-k"), "by_login")
    await _fail(db, admin_client.user, "by_target", target="상품 안내")
    await _fail(db, admin_client.user, "by_code", code="GITHUB_ERROR")
    await _fail(db, admin_client.user, "by_message", message="파일이 너무 커요")

    assert await _ids(admin_client, q="민기") == ["by_name"]
    assert await _ids(admin_client, q="LKW") == ["by_login"]
    assert await _ids(admin_client, q=" 상품 ") == ["by_target"]
    assert await _ids(admin_client, q="github") == ["by_code"]
    assert await _ids(admin_client, q="너무 커요") == ["by_message"]
    assert await _ids(admin_client, q="너무 커요", kind="embedding") == []


async def test_search_wildcards_are_literal(db, admin_client):
    await _fail(db, admin_client.user, "percent", target="50%.csv", code="X")
    await _fail(db, admin_client.user, "underscore", target="a_b.csv", code="X")
    await _fail(db, admin_client.user, "plain", target="a-b.csv", code="X")
    assert await _ids(admin_client, q="%") == ["percent"]
    assert await _ids(admin_client, q="a_b") == ["underscore"]


async def test_newest_first_ties_by_id_and_paging(db, admin_client):
    await _fail(db, admin_client.user, "old")
    for failure_id in ("c", "a", "b"):
        await _fail(db, admin_client.user, failure_id, minutes=1)
    assert await _ids(admin_client) == ["a", "b", "c", "old"]

    res = await admin_client.client.get("/admin/failures", params={"limit": 2, "offset": 1})
    assert [i["failure_id"] for i in res.json()["items"]] == ["b", "c"]
    assert res.json()["total"] == 4
