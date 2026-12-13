"""Client for OBot's internal embedding server (spec F-15, §3): OpenAI-compatible
`POST {OBOT_EMBED_SERVER_URL}/embeddings`. Used by `obot`-mode PR jobs and the public
embedding API (app/routers/embed.py)."""

import asyncio
import logging

import httpx
import numpy as np

from app.config import get_settings
from app.pipeline import retry
from app.pipeline.limits import EMBEDS

log = logging.getLogger(__name__)

EMBED_MODEL = "obot-embed"
EMBED_DIM = 1024  # Qwen3-Embedding-4B is 2560 natively; MRL lets us keep the first 1024 (§3)
BATCH = 64
QUERY_TIMEOUT = 20.0  # public API calls, under the generated client's 30 s


class EmbedError(Exception):
    """The embedding server failed. The message is safe to show users."""


class EmbedBusy(EmbedError):
    """Waited too long for the embedder (it is shared with PR jobs)."""


def _headers() -> dict[str, str]:
    key = get_settings().obot_embed_server_key
    return {"Authorization": f"Bearer {key}"} if key else {}


async def _acquire(wait: float | None) -> None:
    try:
        await asyncio.wait_for(EMBEDS.acquire(), wait)
    except TimeoutError:
        raise EmbedBusy("임베딩 서버가 바빠요. 잠시 뒤 다시 시도해 주세요") from None


async def _post(
    client: httpx.AsyncClient,
    batch: list[str],
    *,
    wait: float | None = None,
    http_timeout: float = 120,
    retries: int = retry.RETRIES,
) -> dict:
    url = f"{get_settings().obot_embed_server_url}/embeddings"
    body = {"model": EMBED_MODEL, "input": batch}

    async def request() -> httpx.Response:
        await _acquire(wait)
        try:
            return await client.post(url, json=body, headers=_headers(), timeout=http_timeout)
        finally:
            EMBEDS.release()

    r = await retry.send(request, label="embedding", retries=retries)
    if r is None:
        raise EmbedError("임베딩 서버 호출에 실패했어요. 잠시 뒤 다시 시도해 주세요")
    try:
        return r.json()
    except ValueError:
        raise EmbedError("임베딩 서버 응답 형식이 올바르지 않아요") from None


def _rows(body: dict, n: int) -> np.ndarray:
    try:
        data = sorted(body["data"], key=lambda d: d["index"])
        if [d["index"] for d in data] != list(range(n)):
            raise ValueError("rows missing")
        v = np.asarray([d["embedding"] for d in data], dtype=np.float32)
    except (KeyError, TypeError, ValueError):
        raise EmbedError("임베딩 서버 응답 형식이 올바르지 않아요") from None
    if v.ndim != 2 or v.shape[1] < EMBED_DIM or not np.isfinite(v).all():
        raise EmbedError("임베딩 서버 응답 형식이 올바르지 않아요")
    v = v[:, :EMBED_DIM]
    norms = np.linalg.norm(v, axis=1, keepdims=True)
    return v / np.where(norms == 0, 1, norms)


def _tokens(body: dict) -> int:
    usage = body.get("usage")
    n = usage.get("total_tokens", usage.get("prompt_tokens")) if isinstance(usage, dict) else None
    return n if isinstance(n, int) and n >= 0 else 0


async def embed_batch(
    texts: list[str], client: httpx.AsyncClient, wait: float
) -> tuple[np.ndarray, int]:
    """One request for the public API: vectors and the embedder's token count. One attempt with a
    short timeout (the caller retries; generated clients wait 30 s), and EmbedBusy after `wait`
    seconds in the queue, so the shared GPU slot is never held for a caller that has gone."""
    body = await _post(client, texts, wait=wait, http_timeout=QUERY_TIMEOUT, retries=0)
    return _rows(body, len(texts)), _tokens(body)


async def embed_chunks(texts: list[str], client: httpx.AsyncClient) -> np.ndarray:
    if not texts:
        return np.zeros((0, EMBED_DIM), dtype=np.float32)
    parts = []
    for start in range(0, len(texts), BATCH):
        batch = texts[start : start + BATCH]
        parts.append(_rows(await _post(client, batch), len(batch)))
    return np.vstack(parts)
