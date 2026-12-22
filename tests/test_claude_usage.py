"""F-16 Claude usage: every Messages API response is counted; GET /admin/claude-usage."""

import asyncio
import json
from datetime import date, datetime

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.dialects import mysql

from app import claude_usage
from app.config import get_settings
from app.documents.schema import analyze
from app.models import ClaudeUsage
from app.pipeline import claude_fill
from app.routers import admin
from app.templating import default_slots

WRITE = claude_usage._write  # the real writer, before conftest swaps it out
FAKE_KEY = "fake-claude-key"  # noqa: S105  never a real key


@pytest.fixture(autouse=True)
def use_test_db(monkeypatch, sessionmaker):
    monkeypatch.setattr(claude_usage, "_write", WRITE)  # undo conftest's no_claude_usage_db
    monkeypatch.setattr(claude_usage, "get_db_factory", lambda: sessionmaker)


async def _rows(db) -> list[tuple]:
    db.expire_all()
    rows = (await db.scalars(select(ClaudeUsage))).all()
    return [(r.model, r.purpose, r.requests, r.input_tokens, r.output_tokens) for r in rows]


async def test_record_adds_up_per_day_model_and_purpose(db):
    usage = {"input_tokens": 100, "cache_read_input_tokens": 20, "output_tokens": 30}
    await claude_usage.record("claude-sonnet-5-5", "fill", {"usage": usage})
    await claude_usage.record("claude-sonnet-5-5", "fill", {"usage": usage})
    await claude_usage.record("claude-sonnet-5-5", "prompt_draft", {"usage": usage})
    assert sorted(await _rows(db)) == [
        ("claude-sonnet-5-5", "fill", 2, 240, 60),
        ("claude-sonnet-5-5", "prompt_draft", 1, 120, 30),
    ]


async def test_record_skips_a_response_without_usage_and_bad_counts(db):
    await claude_usage.record("m", "fill", {"content": []})
    await claude_usage.record("m", "fill", {"usage": {"input_tokens": -5, "output_tokens": "x"}})
    assert await _rows(db) == [("m", "fill", 1, 0, 0)]


async def test_record_never_raises_when_the_db_fails(monkeypatch):
    def broken():
        raise RuntimeError("db down")

    monkeypatch.setattr(claude_usage, "get_db_factory", broken)
    await claude_usage.record("m", "fill", {"usage": {"input_tokens": 1, "output_tokens": 1}})


async def test_slot_fill_records_its_claude_tokens(db, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    get_settings.cache_clear()
    records = [{"name": f"item {i}", "price": i * 100} for i in range(5)]
    slots = default_slots(records, "p.csv").model_dump()
    slots.pop("config_source")
    slots["config"]["doc_summary"] = "상품 목록"

    def reply(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["model"] == "claude-sonnet-5-5"
        return httpx.Response(
            200,
            json={
                "model": "claude-sonnet-5-5-20260401",  # responses name a dated snapshot
                "content": [{"type": "tool_use", "name": "fill_slots", "input": slots}],
                "usage": {"input_tokens": 1500, "output_tokens": 400},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        await claude_fill.fill("상품", "p.csv", analyze(records), records, client)
    get_settings.cache_clear()
    assert await _rows(db) == [("claude-sonnet-5-5", "fill", 1, 1500, 400)]


async def test_a_slow_db_does_not_hold_up_the_call(monkeypatch):
    async def slow(*_args):
        await asyncio.sleep(10)

    monkeypatch.setattr(claude_usage, "_write", slow)
    monkeypatch.setattr(claude_usage, "RECORD_TIMEOUT", 0.05)
    usage = {"usage": {"input_tokens": 1, "output_tokens": 1}}
    await asyncio.wait_for(claude_usage.record("m", "fill", usage), timeout=1)


def test_mysql_upsert_adds_to_the_stored_row():
    sql = str(claude_usage._upsert("mysql", "m", "fill", 5, 7).compile(dialect=mysql.dialect()))
    assert "ON DUPLICATE KEY UPDATE" in sql
    assert "requests = (claude_usage.requests + %s)" in sql


# --- GET /admin/claude-usage -------------------------------------------------------------

NOW = datetime(2026, 12, 21, 9, 0)


@pytest.fixture
async def seeded(db, monkeypatch):
    monkeypatch.setattr(admin, "utcnow", lambda: NOW)
    sonnet = "claude-sonnet-5-5"
    db.add_all(
        [  # $2 + $1 = $3, this month, in 7d
            ClaudeUsage(day=date(2026, 12, 20), model=sonnet, purpose="fill", requests=4,
                        input_tokens=1_000_000, output_tokens=100_000),
            # $0.2 + $0.1 = $0.3, this month, in 30d only
            ClaudeUsage(day=date(2026, 12, 10), model=sonnet, purpose="prompt_draft",
                        requests=2, input_tokens=100_000, output_tokens=10_000),
            # $2, last month, in 30d
            ClaudeUsage(day=date(2026, 11, 25), model=sonnet, purpose="fill", requests=1,
                        input_tokens=1_000_000, output_tokens=0),
            # no known price, in "all" only
            ClaudeUsage(day=date(2026, 9, 1), model="mystery-model", purpose="fill",
                        requests=1, input_tokens=10, output_tokens=10),
        ]
    )  # fmt: skip
    await db.commit()


async def test_claude_usage_7d(seeded, admin_client, monkeypatch):
    monkeypatch.setenv("OBOT_CLAUDE_MONTHLY_BUDGET_USD", "20")
    get_settings.cache_clear()
    res = await admin_client.client.get("/admin/claude-usage?period=7d")
    get_settings.cache_clear()
    assert res.status_code == 200
    body = res.json()
    assert body["requests"] == 4
    assert body["estimated_cost_usd"] == 3.0
    assert [p["purpose"] for p in body["by_purpose"]] == ["fill"]
    assert [d["day"] for d in body["daily"]] == ["2026-12-20"]
    assert body["month"] == {"estimated_cost_usd": 3.3, "budget_usd": 20.0}
    assert body["unpriced_models"] == []


async def test_claude_usage_30d_is_the_default_and_days_are_oldest_first(seeded, admin_client):
    body = (await admin_client.client.get("/admin/claude-usage")).json()
    assert body["period"] == "30d"
    assert body["requests"] == 7
    assert body["input_tokens"] == 2_100_000
    assert body["estimated_cost_usd"] == 5.3
    assert [d["day"] for d in body["daily"]] == ["2026-11-25", "2026-12-10", "2026-12-20"]
    by = {p["purpose"]: p["estimated_cost_usd"] for p in body["by_purpose"]}
    assert by == {"fill": 5.0, "prompt_draft": 0.3}
    assert body["month"] == {"estimated_cost_usd": 3.3, "budget_usd": None}


async def test_claude_usage_all_lists_unpriced_models(seeded, admin_client):
    body = (await admin_client.client.get("/admin/claude-usage?period=all")).json()
    assert body["requests"] == 8
    assert body["estimated_cost_usd"] == 5.3  # the unpriced model counts 0
    assert body["unpriced_models"] == ["mystery-model"]


async def test_claude_usage_empty_is_zero(admin_client):
    body = (await admin_client.client.get("/admin/claude-usage")).json()
    assert body["requests"] == 0
    assert body["by_purpose"] == [] and body["daily"] == []


async def test_claude_usage_rejects_unknown_period(admin_client):
    res = await admin_client.client.get("/admin/claude-usage?period=1y")
    assert res.status_code == 400


async def test_claude_usage_is_admin_only(user_client):
    assert (await user_client.client.get("/admin/claude-usage")).status_code == 403
