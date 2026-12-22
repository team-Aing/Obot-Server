"""POST /embed/v1/embeddings (F-15, #33). The embedding server is faked; no network."""

import asyncio
import json

import httpx
import numpy as np
import pytest
from sqlalchemy import select

from app import keys
from app.config import get_settings
from app.http import shared_http
from app.models import Rag, UsageRecord, new_id
from app.pipeline import embed
from app.routers import embed as embed_api
from app.routers import metered
from tests.conftest import make_user

URL = "/embed/v1/embeddings"


class FakeEmbedder:
    def __init__(self):
        self.status = 200
        self.calls: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.calls.append(body)
        if self.status != 200:
            return httpx.Response(self.status)
        data = [{"index": i, "embedding": [3.0] + [0.0] * 2559} for i in range(len(body["input"]))]
        return httpx.Response(
            200, json={"data": data, "usage": {"prompt_tokens": 7, "total_tokens": 7}}
        )


@pytest.fixture
def embedder(app, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_SERVER_URL", "http://embed.test/v1")
    get_settings.cache_clear()
    fake = FakeEmbedder()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    app.dependency_overrides[shared_http] = lambda: client
    metered._recent.clear()
    embed_api._rag_turns.clear()
    yield fake
    get_settings.cache_clear()


@pytest.fixture
async def key(db) -> str:
    user = await make_user(db)
    rag = Rag(rag_id=new_id("rag_"), user_id=user.user_id, embedding_mode="obot")
    db.add(rag)
    await db.flush()
    _, raw = await keys.issue_key(db, rag.rag_id)
    await db.commit()
    return raw


def _post(client, raw, body=None):
    body = body or {"model": "obot-embed", "input": ["환불은 며칠 걸려요?"]}
    return client.post(URL, json=body, headers={"Authorization": f"Bearer {raw}"})


async def test_returns_openai_shaped_normalized_1024_vectors(client, embedder, key, db):
    res = await _post(
        client, key, {"model": "obot-embed", "input": "질문", "encoding_format": "float"}
    )
    assert res.status_code == 200
    body = res.json()
    assert body["object"] == "list" and body["model"] == "obot-embed"
    assert body["usage"] == {"prompt_tokens": 7, "total_tokens": 7}
    vec = np.asarray(body["data"][0]["embedding"])
    assert body["data"][0]["index"] == 0 and vec.shape == (1024,)
    assert np.isclose(np.linalg.norm(vec), 1.0)
    assert embedder.calls[0]["input"] == ["질문"]
    usage = (await db.execute(select(UsageRecord))).scalars().one()
    assert (usage.requests, usage.tokens) == (1, 7)


async def test_usage_adds_up_per_day(client, embedder, key, db):
    for _ in range(3):
        assert (await _post(client, key)).status_code == 200
    usage = (await db.execute(select(UsageRecord))).scalars().one()
    await db.refresh(usage)
    assert (usage.requests, usage.tokens) == (3, 21)


@pytest.mark.parametrize("header", ["", "Bearer ", "Bearer obk_live_wrong", "Basic abc"])
async def test_bad_key_is_401(client, embedder, key, header):
    res = await client.post(
        URL, json={"model": "obot-embed", "input": "q"}, headers={"Authorization": header}
    )
    assert res.status_code == 401 and res.json()["error"]["code"] == "UNAUTHORIZED"
    assert embedder.calls == []


async def test_revoked_key_is_401(client, embedder, key, db):
    rag_id = (await keys.verify_embed_key(db, key)).rag_id
    await keys.revoke_keys(db, rag_id)
    await db.commit()
    assert (await _post(client, key)).status_code == 401


@pytest.mark.parametrize(
    "body",
    [
        {"model": "obot-embed-v1", "input": "q"},
        {"model": "obot-embed", "input": []},
        {"model": "obot-embed", "input": ["q"] * 33},
        {"model": "obot-embed", "input": ["x" * 4001]},
        {"model": "obot-embed", "input": [""]},
    ],
)
async def test_invalid_request_is_400(client, embedder, key, body):
    res = await _post(client, key, body)
    assert res.status_code == 400 and res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert embedder.calls == []


async def test_embedder_failure_is_502_and_not_counted(client, embedder, key, db, monkeypatch):
    async def no_sleep(_):
        pass

    monkeypatch.setattr(embed.retry, "_sleep", no_sleep)
    embedder.status = 500
    res = await _post(client, key)
    assert res.status_code == 502 and res.json()["error"]["code"] == "EMBED_ERROR"
    assert len(embedder.calls) == 1  # one attempt: the GPU slot is not held for retries
    assert (await db.execute(select(UsageRecord))).scalars().all() == []


async def test_busy_embedder_is_503(client, embedder, key, monkeypatch):
    monkeypatch.setattr(embed_api, "BUSY_WAIT", 0.01)
    monkeypatch.setattr(embed, "EMBEDS", asyncio.Semaphore(1))
    await embed.EMBEDS.acquire()  # a PR job holds the embedder
    res = await _post(client, key)
    assert res.status_code == 503 and res.json()["error"]["code"] == "EMBED_UNAVAILABLE"


async def test_no_embed_server_is_503(client, embedder, key, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_SERVER_URL", "")
    get_settings.cache_clear()
    res = await _post(client, key)
    assert res.status_code == 503 and res.json()["error"]["code"] == "EMBED_UNAVAILABLE"


async def test_requests_per_minute_limit(client, embedder, key, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_RPM", "2")
    get_settings.cache_clear()
    codes = [(await _post(client, key)).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


async def test_tokens_per_day_limit(client, embedder, key, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_TOKENS_PER_DAY", "10")
    get_settings.cache_clear()
    codes = [(await _post(client, key)).status_code for _ in range(3)]
    assert codes == [200, 200, 429]  # 7, then 14 ≥ 10 blocks the third


async def test_no_limits_by_default(client, embedder, key):
    codes = {(await _post(client, key)).status_code for _ in range(5)}
    assert codes == {200}


async def test_key_never_logged(client, embedder, key, caplog, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_RPM", "1")
    get_settings.cache_clear()
    await _post(client, key)
    await _post(client, key)
    assert key not in caplog.text


async def test_body_needs_a_key_first_and_is_bounded(client, embedder, key):
    huge = {"model": "obot-embed", "input": ["x" * 4000] * 400}
    keyless = await client.post(URL, json=huge)
    assert keyless.status_code == 401  # rejected before the body is read
    res = await _post(client, key, huge)
    assert res.status_code == 400 and res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert embedder.calls == []


async def test_malformed_json_is_400(client, embedder, key):
    res = await client.post(URL, content=b"{not json", headers={"Authorization": f"Bearer {key}"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_non_json_reply_is_502(client, embedder, key, app):
    bad = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>"))
    )
    app.dependency_overrides[shared_http] = lambda: bad
    res = await _post(client, key)
    assert res.status_code == 502 and res.json()["error"]["code"] == "EMBED_ERROR"


def test_mysql_usage_upsert_adds_to_the_existing_row():
    from sqlalchemy.dialects import mysql

    sql = str(metered.usage_upsert("mysql", "key_1", 7).compile(dialect=mysql.dialect()))
    assert "ON DUPLICATE KEY UPDATE" in sql
    assert "requests = (usage_records.requests + " in sql
    assert "tokens = (usage_records.tokens + " in sql


async def _rotate(db, raw: str) -> str:
    rag_id = (await keys.verify_embed_key(db, raw)).rag_id
    await keys.revoke_keys(db, rag_id)
    _, new_raw = await keys.issue_key(db, rag_id)
    await db.commit()
    return new_raw


async def test_rotating_the_key_keeps_the_daily_token_limit(client, embedder, key, db, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_TOKENS_PER_DAY", "10")
    get_settings.cache_clear()
    assert [(await _post(client, key)).status_code for _ in range(2)] == [200, 200]
    new_key = await _rotate(db, key)
    assert (await _post(client, new_key)).status_code == 429


async def test_rotating_the_key_keeps_the_rpm_limit(client, embedder, key, db, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_RPM", "1")
    get_settings.cache_clear()
    assert (await _post(client, key)).status_code == 200
    new_key = await _rotate(db, key)
    assert (await _post(client, new_key)).status_code == 429


async def test_parallel_requests_cannot_overshoot_the_daily_limit(
    client, embedder, key, monkeypatch
):
    monkeypatch.setenv("OBOT_EMBED_TOKENS_PER_DAY", "10")
    get_settings.cache_clear()
    codes = sorted(
        r.status_code for r in await asyncio.gather(*(_post(client, key) for _ in range(5)))
    )
    assert codes == [200, 200, 429, 429, 429]  # 7, 14 ≥ 10: the rest are blocked, not let through


async def test_requests_queued_too_long_on_one_rag_get_503(client, embedder, key, db, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_TOKENS_PER_DAY", "1000")
    get_settings.cache_clear()
    monkeypatch.setattr(embed_api, "BUSY_WAIT", 0.01)
    rag_id = (await keys.verify_embed_key(db, key)).rag_id
    async with embed_api._rag_turn(rag_id):
        res = await _post(client, key)
    assert res.status_code == 503 and res.json()["error"]["code"] == "EMBED_UNAVAILABLE"


async def test_failed_request_releases_the_rag_turn(client, embedder, key, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_TOKENS_PER_DAY", "1000")
    get_settings.cache_clear()
    embedder.status = 500
    assert (await _post(client, key)).status_code == 502
    embedder.status = 200
    assert (await _post(client, key)).status_code == 200
