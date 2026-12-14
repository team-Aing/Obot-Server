"""OBot embedding API (spec F-15, §7 #33): OpenAI-compatible, authorized by a RAG's `obk_` key.
Generated chatbots in `obot` mode call it to embed each question."""

import asyncio
import logging
import time
from contextlib import asynccontextmanager, nullcontext

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.errors import ApiError
from app.http import shared_http
from app.models import ApiKey
from app.pipeline import embed
from app.routers import metered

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


_embed_key = metered.key_auth("embed", "OBot 임베딩 키가 올바르지 않아요")

# shortcut: per-process (one worker, F-17); entries live until restart
_rag_turns: dict[str, asyncio.Lock] = {}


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


@router.post(
    "/embeddings",
    response_model=EmbedRes,
    openapi_extra=metered.json_body(EmbedReq),
)
async def create_embeddings(
    request: Request,
    key: ApiKey = Depends(_embed_key),
    db: AsyncSession = Depends(get_session),
    client: httpx.AsyncClient = Depends(shared_http),
) -> EmbedRes:
    req = await metered.read_json(request, EmbedReq, MAX_BODY)
    cfg = get_settings()
    if not cfg.obot_embed_server_url:
        raise ApiError(503, "EMBED_UNAVAILABLE", "OBot 임베딩 서버가 설정되지 않았어요")
    metered.check_rpm(key, cfg.obot_embed_rpm)
    start = time.monotonic()
    limit = cfg.obot_embed_tokens_per_day
    async with _rag_turn(key.rag_id) if limit else nullcontext():
        await metered.check_tokens(db, key, limit)
        await db.commit()  # give the connection back while the embedder works
        wait = max(0.0, BUSY_WAIT - (time.monotonic() - start))  # both queues share one wait
        try:
            vectors, tokens = await embed.embed_batch(req.input, client, wait)
        except embed.EmbedBusy as e:
            raise ApiError(503, "EMBED_UNAVAILABLE", str(e)) from None
        except embed.EmbedError as e:
            raise ApiError(502, "EMBED_ERROR", str(e)) from None
        await metered.record_usage(db, key, tokens)
    rows = [EmbedRow(index=i, embedding=v) for i, v in enumerate(vectors.tolist())]
    return EmbedRes(
        data=rows,
        model=embed.EMBED_MODEL,
        usage=EmbedUsage(prompt_tokens=tokens, total_tokens=tokens),
    )
