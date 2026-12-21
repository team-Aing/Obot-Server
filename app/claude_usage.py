"""OBot's own Claude spend (spec F-16): token counts per day, model and purpose, and the
estimated cost. Only numbers are stored, never prompt or response text."""

import asyncio
import logging
from typing import Literal

from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db import get_sessionmaker
from app.models import ClaudeUsage, utcnow

log = logging.getLogger(__name__)

RECORD_TIMEOUT = 2.0  # seconds; a slow DB must not hold up the Claude call it measures

Purpose = Literal["fill", "prompt_draft"]

# USD per million tokens (input, output), Anthropic list prices as of 2026-11.
# shortcut: hard-coded; update when Anthropic changes prices or OBOT_FILL_MODEL gets a new model
PRICES: dict[str, tuple[float, float]] = {
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-haiku-5-5": (0.1, 0.5),
}


def get_db_factory() -> async_sessionmaker[AsyncSession]:
    """Session factory for recording outside a request (overridden in tests)."""
    return get_sessionmaker()


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """Estimated cost; 0 for a model with no known price."""
    price_in, price_out = PRICES.get(model, (0.0, 0.0))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


def _upsert(dialect: str, model: str, purpose: Purpose, input_tokens: int, output_tokens: int):
    row = {
        "day": utcnow().date(),
        "model": model[:64],
        "purpose": purpose,
        "requests": 1,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    add = {
        "requests": ClaudeUsage.requests + 1,
        "input_tokens": ClaudeUsage.input_tokens + input_tokens,
        "output_tokens": ClaudeUsage.output_tokens + output_tokens,
    }
    if dialect == "mysql":
        return mysql_insert(ClaudeUsage).values(**row).on_duplicate_key_update(**add)
    stmt = sqlite_insert(ClaudeUsage).values(**row)
    return stmt.on_conflict_do_update(index_elements=["day", "model", "purpose"], set_=add)


def _count(usage: dict, key: str) -> int:
    value = usage.get(key)
    return value if isinstance(value, int) and value >= 0 else 0


async def record(model: str, purpose: Purpose, response: dict) -> None:
    """Add one Messages API response's `usage` to today's row under `model`, the model OBot
    asked for (a response may name a dated snapshot that PRICES does not list). Never raises:
    losing a count must not fail the Claude call it measures."""
    usage = response.get("usage")
    if not isinstance(usage, dict):
        return
    # cache writes and reads are input too; OBot does not use prompt caching today
    input_tokens = sum(
        _count(usage, k)
        for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    output_tokens = _count(usage, "output_tokens")
    try:
        await asyncio.wait_for(
            _write(model, purpose, input_tokens, output_tokens), timeout=RECORD_TIMEOUT
        )
    except Exception:  # noqa: BLE001 — accounting only; the call already succeeded
        log.warning("claude usage not recorded (%s)", purpose, exc_info=True)


async def _write(model: str, purpose: Purpose, input_tokens: int, output_tokens: int) -> None:
    async with get_db_factory()() as db:
        dialect = db.bind.dialect.name
        await db.execute(_upsert(dialect, model, purpose, input_tokens, output_tokens))
        await db.commit()
