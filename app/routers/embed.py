"""OBot embedding API (spec F-15, §7 #33): OpenAI-compatible, authorized by a RAG's `obk_` key.
Generated chatbots in `obot` mode call it to embed each question."""

import asyncio
import logging
import time
from collections import deque
from contextlib import asynccontextmanager, nullcontext

import httpx
from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, ValidationError, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.config import get_settings
from app.db import get_session
from app.errors import ApiError
from app.http import shared_http
from app.models import ApiKey, UsageRecord, utcnow
from app.pipeline import embed

log = logging.getLogger(__name__)

router = APIRouter(prefix="/embed/v1", tags=["embedding"])

MAX_INPUTS = 32  # decided 2026-12-13; generated code sends one question at a time
MAX_CHARS = 4000
BUSY_WAIT = 10.0  # seconds in the embedder queue (shared with PR jobs) before a 503
MAX_BODY = 1_048_576  # 32 × 4000 chars fit even fully \u-escaped


class EmbedReq(BaseModel):
    model: str  # other OpenAI fields (encoding_format, user, ...) are ignored
    input: str | list[str]

    @field_validator("model")
    @classmethod
    def _known_model(cls, v: str) -> str:
        if v != embed.EMBED_MODEL:
            raise ValueError(f"model은 {embed.EMBED_MODEL}만 쓸 수 있어요")
        return v

    @field_validator("input")
    @classmethod
    def _bounded(cls, v: str | list[str]) -> list[str]:
        texts = [v] if isinstance(v, str) else v
        if not 1 <= len(texts) <= MAX_INPUTS:
            raise ValueError(f"input은 1~{MAX_INPUTS}개여야 해요")
        if any(not t or len(t) > MAX_CHARS for t in texts):
            raise ValueError(f"input 문장은 1~{MAX_CHARS}자여야 해요")
        return texts


class EmbedRow(BaseModel):
    object: str = "embedding"
    index: int
    embedding: list[float]


class EmbedUsage(BaseModel):
    prompt_tokens: int
    total_tokens: int


class EmbedRes(BaseModel):
    object: str = "list"
    data: list[EmbedRow]
    model: str
    usage: EmbedUsage


async def _embed_key(
    authorization: str = Header(""), db: AsyncSession = Depends(get_session)
) -> ApiKey:
    scheme, _, raw = authorization.partition(" ")
    key = await keys.verify_embed_key(db, raw.strip()) if scheme.lower() == "bearer" else None
    await db.commit()  # return the connection: the body is read next, and a client may be slow
    if key is None:
        raise ApiError(401, "UNAUTHORIZED", "OBot 임베딩 키가 올바르지 않아요")
    return key


# shortcut: per-process request window; correct while the server runs one uvicorn worker (F-17),
# move to Redis or MySQL if it ever runs several
_recent: dict[str, deque[float]] = {}
_rag_turns: dict[str, asyncio.Lock] = {}  # shortcut: as _recent; entries live until restart


def _check_rpm(key: ApiKey, limit: int) -> None:
    if not limit:
        return
    now = time.monotonic()
    window = _recent.setdefault(key.rag_id, deque())  # per RAG: rotating the key must not reset it
    while window and window[0] <= now - 60:
        window.popleft()
    if len(window) >= limit:
        log.warning("embed rate limit hit for rag %s via key %s", key.rag_id, key.prefix)
        raise ApiError(429, "RATE_LIMITED", "요청이 너무 많아요. 잠시 뒤 다시 시도해 주세요")
    window.append(now)


async def _check_tokens(db: AsyncSession, key: ApiKey, limit: int) -> None:
    if not limit:
        return
    # every key of the RAG counts, revoked ones too: rotating the key must not reset the limit
    q = (
        select(func.sum(UsageRecord.tokens))
        .join(ApiKey, ApiKey.key_id == UsageRecord.key_id)
        .where(ApiKey.rag_id == key.rag_id, UsageRecord.day == utcnow().date())
    )
    if (await db.scalar(q) or 0) >= limit:
        log.warning("embed daily token limit hit for rag %s via key %s", key.rag_id, key.prefix)
        raise ApiError(429, "RATE_LIMITED", "오늘 쓸 수 있는 임베딩 토큰을 다 썼어요")


def usage_upsert(dialect: str, key_id: str, tokens: int):
    """One atomic statement adding a request and its tokens to the key's row for today."""
    row = {"key_id": key_id, "day": utcnow().date(), "requests": 1, "tokens": tokens}
    add = {"requests": UsageRecord.requests + 1, "tokens": UsageRecord.tokens + tokens}
    if dialect == "mysql":
        return mysql_insert(UsageRecord).values(**row).on_duplicate_key_update(**add)
    stmt = sqlite_insert(UsageRecord).values(**row)
    return stmt.on_conflict_do_update(index_elements=["key_id", "day"], set_=add)


@asynccontextmanager
async def _rag_turn(rag_id: str):
    """One request per RAG from token check to usage write, so parallel requests cannot all pass
    the check before any is counted. The GPU runs one batch at a time anyway (EMBEDS)."""
    lock = _rag_turns.setdefault(rag_id, asyncio.Lock())
    try:
        await asyncio.wait_for(lock.acquire(), BUSY_WAIT)
    except TimeoutError:
        raise ApiError(
            503, "EMBED_UNAVAILABLE", "요청이 밀려 있어요. 잠시 뒤 다시 시도해 주세요"
        ) from None
    try:
        yield
    finally:
        lock.release()


async def _record_usage(db: AsyncSession, key: ApiKey, tokens: int) -> None:
    await db.execute(usage_upsert(db.bind.dialect.name, key.key_id, tokens))
    await db.commit()


async def _read_req(request: Request) -> EmbedReq:
    """The body is read only after the key checks out, and at most MAX_BODY bytes of it: this is
    a public endpoint, so a keyless client must not make the server buffer a huge body."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise ApiError(400, "VALIDATION_ERROR", "요청 본문이 너무 커요")
    try:
        return EmbedReq.model_validate_json(bytes(body))
    except ValidationError as e:
        msg = e.errors()[0].get("msg", "요청 형식이 올바르지 않아요").removeprefix("Value error, ")
        raise ApiError(400, "VALIDATION_ERROR", msg) from None


@router.post(
    "/embeddings",
    response_model=EmbedRes,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": EmbedReq.model_json_schema()}},
        }
    },
)
async def create_embeddings(
    request: Request,
    key: ApiKey = Depends(_embed_key),
    db: AsyncSession = Depends(get_session),
    client: httpx.AsyncClient = Depends(shared_http),
) -> EmbedRes:
    req = await _read_req(request)
    cfg = get_settings()
    if not cfg.obot_embed_server_url:
        raise ApiError(503, "EMBED_UNAVAILABLE", "OBot 임베딩 서버가 설정되지 않았어요")
    _check_rpm(key, cfg.obot_embed_rpm)
    start = time.monotonic()
    limit = cfg.obot_embed_tokens_per_day
    async with _rag_turn(key.rag_id) if limit else nullcontext():
        await _check_tokens(db, key, limit)
        await db.commit()  # give the connection back while the embedder works
        wait = max(0.0, BUSY_WAIT - (time.monotonic() - start))  # both queues share one wait
        try:
            vectors, tokens = await embed.embed_batch(req.input, client, wait)
        except embed.EmbedBusy as e:
            raise ApiError(503, "EMBED_UNAVAILABLE", str(e)) from None
        except embed.EmbedError as e:
            raise ApiError(502, "EMBED_ERROR", str(e)) from None
        await _record_usage(db, key, tokens)
    rows = [EmbedRow(index=i, embedding=v) for i, v in enumerate(vectors.tolist())]
    return EmbedRes(
        data=rows,
        model=embed.EMBED_MODEL,
        usage=EmbedUsage(prompt_tokens=tokens, total_tokens=tokens),
    )
