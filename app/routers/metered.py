"""Shared plumbing of OBot's public model APIs (F-15 embedding, F-15a LLM): key auth by kind,
per-RAG limits per key kind, daily usage records, and bounded body reads."""

import logging
import time
from collections import deque
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Depends, Header, Request
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.db import get_session
from app.errors import ApiError
from app.models import ApiKey, UsageRecord, utcnow

log = logging.getLogger(__name__)


def key_auth(kind: keys.Kind, message: str) -> Callable[..., Coroutine[Any, Any, ApiKey]]:
    """A dependency resolving the Bearer header to an active `kind` key, else 401 `message`."""

    async def dependency(
        authorization: str = Header(""), db: AsyncSession = Depends(get_session)
    ) -> ApiKey:
        scheme, _, raw = authorization.partition(" ")
        key = await keys.verify_key(db, raw.strip(), kind) if scheme.lower() == "bearer" else None
        await db.commit()  # return the connection: the body is read next, and a client may be slow
        if key is None:
            raise ApiError(401, "UNAUTHORIZED", message)
        return key

    return dependency


# shortcut: per-process request window; correct while the server runs one uvicorn worker (F-17),
# move to Redis or MySQL if it ever runs several
_recent: dict[tuple[str, str], deque[float]] = {}


def check_rpm(key: ApiKey, limit: int) -> None:
    if not limit:
        return
    now = time.monotonic()
    # per RAG and kind: rotating the key must not reset it
    window = _recent.setdefault((key.rag_id, key.kind), deque())
    while window and window[0] <= now - 60:
        window.popleft()
    if len(window) >= limit:
        log.warning("%s rate limit hit for rag %s via key %s", key.kind, key.rag_id, key.prefix)
        raise ApiError(429, "RATE_LIMITED", "요청이 너무 많아요. 잠시 뒤 다시 시도해 주세요")
    window.append(now)


async def check_tokens(db: AsyncSession, key: ApiKey, limit: int) -> None:
    if not limit:
        return
    # every key of the RAG and kind counts, revoked ones too: rotating must not reset the limit
    q = (
        select(func.sum(UsageRecord.tokens))
        .join(ApiKey, ApiKey.key_id == UsageRecord.key_id)
        .where(
            ApiKey.rag_id == key.rag_id,
            ApiKey.kind == key.kind,
            UsageRecord.day == utcnow().date(),
        )
    )
    if (await db.scalar(q) or 0) >= limit:
        log.warning("%s token limit hit for rag %s via key %s", key.kind, key.rag_id, key.prefix)
        raise ApiError(429, "RATE_LIMITED", "오늘 쓸 수 있는 토큰을 다 썼어요")


def usage_upsert(dialect: str, key_id: str, tokens: int):
    """One atomic statement adding a request and its tokens to the key's row for today."""
    row = {"key_id": key_id, "day": utcnow().date(), "requests": 1, "tokens": tokens}
    add = {"requests": UsageRecord.requests + 1, "tokens": UsageRecord.tokens + tokens}
    if dialect == "mysql":
        return mysql_insert(UsageRecord).values(**row).on_duplicate_key_update(**add)
    stmt = sqlite_insert(UsageRecord).values(**row)
    return stmt.on_conflict_do_update(index_elements=["key_id", "day"], set_=add)


async def record_usage(db: AsyncSession, key: ApiKey, tokens: int) -> None:
    key_id, prefix = key.key_id, key.prefix  # a rollback below expires `key`
    await db.execute(usage_upsert(db.bind.dialect.name, key_id, tokens))
    # commit first: the upsert's foreign key holds a shared lock on the api_keys row, so updating
    # that row in the same transaction deadlocks parallel requests
    await db.commit()
    try:
        async with db.begin():  # its own rollback may fail too, so it sits inside the try
            await db.execute(
                update(ApiKey).where(ApiKey.key_id == key_id).values(last_used_at=utcnow())
            )
    except Exception as e:  # the answer is ready and metered: never fail it for a timestamp
        log.warning("last_used_at not stored for key %s: %s", prefix, type(e).__name__)


async def read_json[Req: BaseModel](request: Request, model: type[Req], max_body: int) -> Req:
    """The body is read only after the key checks out, and at most `max_body` bytes of it: this
    is a public endpoint, so a keyless client must not make the server buffer a huge body."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > max_body:
            raise ApiError(400, "VALIDATION_ERROR", "요청 본문이 너무 커요")
    try:
        return model.model_validate_json(bytes(body))
    except ValidationError as e:
        msg = e.errors()[0].get("msg", "요청 형식이 올바르지 않아요").removeprefix("Value error, ")
        raise ApiError(400, "VALIDATION_ERROR", msg) from None


def json_body(model: type[BaseModel]) -> dict:
    """`openapi_extra` documenting a body read with `read_json`."""
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model.model_json_schema()}},
        }
    }
