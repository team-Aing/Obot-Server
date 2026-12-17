"""POST /llm/v1/chat/completions (F-15a, #44). The LLM server is faked; no network."""

import asyncio
import json

import httpx
import pytest
from sqlalchemy import select

from app import keys
from app.config import get_settings
from app.http import shared_http
from app.models import Rag, UsageRecord, new_id
from app.routers import llm as llm_api
from app.routers import metered
from tests.conftest import make_user

URL = "/llm/v1/chat/completions"
SERVER_KEY = "internal-llm-key-not-real"


class FakeLLM:
    def __init__(self):
        self.status = 200
        self.raw: bytes | None = None
        self.raise_error = False
        self.calls: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.raise_error:
            raise httpx.ConnectError("down")
        if self.raw is not None:
            return httpx.Response(200, content=self.raw)
        if self.status != 200:
            return httpx.Response(self.status)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "7일 이내에 환불돼요.",
                            "reasoning_content": "secret chain of thought",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 6, "total_tokens": 26},
                "timings": {"predicted_per_second": 70},
            },
        )

    def body(self, i: int = 0) -> dict:
        return json.loads(self.calls[i].content)


@pytest.fixture
def llm(app, monkeypatch):
    monkeypatch.setenv("OBOT_LLM_SERVER_URL", "http://llm.test/v1")
    monkeypatch.setenv("OBOT_LLM_SERVER_KEY", SERVER_KEY)
    get_settings.cache_clear()
    fake = FakeLLM()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    app.dependency_overrides[shared_http] = lambda: client
    metered._recent.clear()
    yield fake
    get_settings.cache_clear()


async def _rag(db) -> str:
    user = await make_user(db)
    rag = Rag(rag_id=new_id("rag_"), user_id=user.user_id, embedding_mode="user")
    db.add(rag)
    await db.flush()
    return rag.rag_id


@pytest.fixture
async def key(db) -> str:
    _, raw = await keys.issue_key(db, await _rag(db), "llm")
    await db.commit()
    return raw


def _post(client, raw, body=None):
    body = body or {
        "model": llm_api.LLM_MODEL,
        "messages": [{"role": "system", "content": "도우미"}, {"role": "user", "content": "환불?"}],
    }
    return client.post(URL, json=body, headers={"Authorization": f"Bearer {raw}"})


async def test_returns_openai_shaped_answer_and_records_usage(client, llm, key, db):
    res = await _post(client, key)
    assert res.status_code == 200
    data = res.json()
    assert data["object"] == "chat.completion" and data["model"] == llm_api.LLM_MODEL
    assert data["choices"][0]["message"] == {"role": "assistant", "content": "7일 이내에 환불돼요."}
    assert data["choices"][0]["finish_reason"] == "stop"
    assert data["usage"] == {"prompt_tokens": 20, "completion_tokens": 6, "total_tokens": 26}
    assert "reasoning" not in res.text and "timings" not in res.text
    row = (await db.execute(select(UsageRecord))).scalars().one()
    assert (row.requests, row.tokens) == (1, 26)


async def test_forwards_with_server_key_and_thinking_off(client, llm, key):
    body = {
        "model": llm_api.LLM_MODEL,
        "messages": [{"role": "user", "content": "q"}],
        "max_tokens": 9999,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "stream": True,
        "tools": [{"x": 1}],
    }
    assert (await _post(client, key, body)).status_code == 200
    sent = llm.body()
    assert str(llm.calls[0].url) == "http://llm.test/v1/chat/completions"
    assert llm.calls[0].headers["authorization"] == f"Bearer {SERVER_KEY}"
    assert key not in llm.calls[0].content.decode()
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent["max_tokens"] == llm_api.MAX_OUTPUT and sent["stream"] is False
    assert sent["temperature"] == 0.2 and sent["response_format"] == {"type": "json_object"}
    assert "tools" not in sent


async def test_keys_only_work_on_their_own_api(client, llm, db):
    rag_id = await _rag(db)
    _, embed_raw = await keys.issue_key(db, rag_id, "embed")
    _, llm_raw = await keys.issue_key(db, rag_id, "llm")
    await db.commit()
    assert (await _post(client, embed_raw)).status_code == 401
    assert (await _post(client, "")).status_code == 401
    emb = await client.post(
        "/embed/v1/embeddings",
        json={"model": "obot-embed", "input": "q"},
        headers={"Authorization": f"Bearer {llm_raw}"},
    )
    assert emb.status_code == 401
    assert llm.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"model": "gpt-4o", "messages": [{"role": "user", "content": "q"}]},
        {"model": llm_api.LLM_MODEL, "messages": []},
        {"model": llm_api.LLM_MODEL, "messages": [{"role": "tool", "content": "q"}]},
        {"model": llm_api.LLM_MODEL, "messages": [{"role": "user", "content": "x" * 20_001}]},
        {"model": llm_api.LLM_MODEL, "messages": [{"role": "user", "content": "q"}] * 51},
        {
            "model": llm_api.LLM_MODEL,
            "messages": [{"role": "user", "content": "q"}],
            "temperature": 3,
        },
    ],
)
async def test_bad_requests_are_400(client, llm, key, body):
    res = await _post(client, key, body)
    assert res.status_code == 400 and res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert llm.calls == []


async def test_unconfigured_server_is_503(client, llm, key, monkeypatch):
    monkeypatch.setenv("OBOT_LLM_SERVER_URL", "")
    get_settings.cache_clear()
    res = await _post(client, key)
    assert res.status_code == 503 and res.json()["error"]["code"] == "LLM_UNAVAILABLE"


async def test_busy_model_is_503(client, llm, key, monkeypatch):
    monkeypatch.setattr(llm_api, "BUSY_WAIT", 0.01)
    monkeypatch.setattr(llm_api, "GATE", llm_api.TokenGate(budget=100, slots=0))
    res = await _post(client, key)
    assert res.status_code == 503 and res.json()["error"]["code"] == "LLM_UNAVAILABLE"
    assert llm.calls == []


@pytest.mark.parametrize("failure", ["status", "raw", "shape", "content", "network"])
async def test_model_failure_is_502_after_one_attempt(client, llm, key, db, failure):
    if failure == "status":
        llm.status = 500
    elif failure == "raw":
        llm.raw = b"<html>oops</html>"
    elif failure == "shape":
        llm.raw = b'{"choices": []}'
    elif failure == "content":
        llm.raw = b'{"choices": [{"message": {"content": [1]}, "finish_reason": 3}]}'
    else:
        llm.raise_error = True
    res = await _post(client, key)
    assert res.status_code == 502 and res.json()["error"]["code"] == "LLM_ERROR"
    assert len(llm.calls) == 1
    assert (await db.execute(select(UsageRecord))).scalars().first() is None


async def test_slot_is_released_after_a_failure(client, llm, key):
    llm.status = 500
    for _ in range(3):  # more failures than slots: a leaked slot would turn these into 503s
        assert (await _post(client, key)).status_code == 502
    llm.status = 200
    assert (await _post(client, key)).status_code == 200


async def test_daily_tokens_count_llm_use_only(client, llm, db, monkeypatch):
    monkeypatch.setenv("OBOT_LLM_TOKENS_PER_DAY", "30")
    get_settings.cache_clear()
    rag_id = await _rag(db)
    embed_key, _ = await keys.issue_key(db, rag_id, "embed")
    _, llm_raw = await keys.issue_key(db, rag_id, "llm")
    await db.execute(metered.usage_upsert("sqlite", embed_key.key_id, 10_000))  # embedding use
    await db.commit()
    codes = [(await _post(client, llm_raw)).status_code for _ in range(3)]
    assert codes == [200, 200, 429]  # 26, then 52 ≥ 30; the embedding tokens do not count


async def test_rpm_limit(client, llm, key, monkeypatch):
    monkeypatch.setenv("OBOT_LLM_RPM", "1")
    get_settings.cache_clear()
    assert [(await _post(client, key)).status_code for _ in range(2)] == [200, 429]


async def test_keys_never_logged(client, llm, key, caplog, monkeypatch):
    monkeypatch.setenv("OBOT_LLM_RPM", "1")
    get_settings.cache_clear()
    await _post(client, key)
    await _post(client, key)
    llm.status = 500
    monkeypatch.setenv("OBOT_LLM_RPM", "")
    get_settings.cache_clear()
    await _post(client, key)
    assert key not in caplog.text and SERVER_KEY not in caplog.text


async def test_body_needs_a_key_first_and_is_bounded(client, llm, key):
    huge = {"model": llm_api.LLM_MODEL, "messages": [{"role": "user", "content": "x" * 300_000}]}
    assert (await client.post(URL, json=huge)).status_code == 401
    res = await _post(client, key, huge)
    assert res.status_code == 400 and llm.calls == []


async def _run_through(gate, costs, hold_for=0.05):
    """Start one call per cost (in order); return the peak running count and the start order."""
    peak, order = 0, []

    async def call(i, cost):
        nonlocal peak
        async with gate.hold(cost):
            order.append(i)
            peak = max(peak, gate.running)
            await asyncio.sleep(hold_for)

    tasks = []
    for i, c in enumerate(costs):
        tasks.append(asyncio.create_task(call(i, c)))
        await asyncio.sleep(0)  # queue them in this order
    await asyncio.gather(*tasks)
    return peak, order


async def test_gate_runs_short_calls_up_to_the_slot_count():
    peak, _ = await _run_through(llm_api.TokenGate(budget=1000, slots=4), [10] * 8)
    assert peak == 4


async def test_gate_never_lets_calls_overflow_the_shared_context():
    # two calls of 600 do not fit 1000 together: the second waits instead of both failing
    peak, _ = await _run_through(llm_api.TokenGate(budget=1000, slots=4), [600, 600, 600])
    assert peak == 1


async def test_gate_keeps_order_so_a_long_call_is_not_starved():
    gate = llm_api.TokenGate(budget=1000, slots=4)
    _, order = await _run_through(gate, [500, 800, 10, 10, 10])
    assert order.index(1) < order.index(2)  # the short calls queued behind it do not overtake
    assert gate.used == 0 and gate.running == 0


async def test_gate_timeout_leaves_the_line(monkeypatch):
    monkeypatch.setattr(llm_api, "BUSY_WAIT", 0.01)
    gate = llm_api.TokenGate(budget=100, slots=1)
    async with gate.hold(100):
        assert gate.used == 100 and gate.running == 1
        with pytest.raises(llm_api.ApiError):
            async with gate.hold(10):
                pass
    assert gate.used == 0 and gate.running == 0
    async with gate.hold(10):  # the timed-out caller is gone, so the line moves again
        assert gate.running == 1


def test_cost_estimate_errs_high_and_caps_at_the_context():
    small = {"messages": [{"content": "가" * 300}], "max_tokens": 1024}
    assert llm_api._cost(small) == 200 + 8 + 1024
    digits = {"messages": [{"content": "2026-12-16," * 100}], "max_tokens": 0}
    assert llm_api._cost(digits) == 1100 + 8  # digits and symbols count one token each
    huge = {"messages": [{"content": "가" * 40_000}], "max_tokens": 1024}
    assert llm_api._cost(huge) == llm_api.CONTEXT_TOKENS


async def test_gate_gives_capacity_back_when_the_call_fails():
    gate = llm_api.TokenGate(budget=100, slots=2)
    with pytest.raises(llm_api.ApiError):
        async with gate.hold(60):
            raise llm_api.ApiError(502, "LLM_ERROR", "x")  # what _post raises on a model failure
    assert gate.used == 0 and gate.running == 0


async def test_gate_gives_capacity_back_when_a_running_call_is_cancelled():
    gate = llm_api.TokenGate(budget=100, slots=2)
    started = asyncio.Event()

    async def call():
        async with gate.hold(60):
            started.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(call())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gate.used == 0 and gate.running == 0


async def test_cancelled_waiter_leaves_the_line_and_the_next_one_gets_in():
    gate = llm_api.TokenGate(budget=100, slots=1)
    release = asyncio.Event()

    async def holder():
        async with gate.hold(10):
            await release.wait()

    async def waiter():
        async with gate.hold(10):
            return "ran"

    first = asyncio.create_task(holder())
    await asyncio.sleep(0)
    cancelled = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    second = asyncio.create_task(waiter())
    await asyncio.sleep(0)
    cancelled.cancel()
    release.set()
    assert await second == "ran"
    await first
    assert gate.used == 0 and gate.running == 0
