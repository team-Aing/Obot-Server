"""Client for OBot's internal embedding server (spec F-15, §3): OpenAI-compatible
`POST {OBOT_EMBED_SERVER_URL}/embeddings`. Used only by `obot`-mode PR jobs."""

import asyncio
import logging

import httpx
import numpy as np

from app.config import get_settings
from app.pipeline.limits import EMBEDS

log = logging.getLogger(__name__)

EMBED_MODEL = "obot-embed-v1"
EMBED_DIM = 1024  # Qwen3-Embedding-4B is 2560 natively; MRL lets us keep the first 1024 (§3)
BATCH = 64
RETRIES = 2
_RETRY_STATUS = {408, 429, 500, 502, 503, 504}


class EmbedError(Exception):
    """The embedding server failed. The message is safe to show users."""


async def _sleep(seconds: float) -> None:  # patched in tests
    await asyncio.sleep(seconds)


def _headers() -> dict[str, str]:
    key = get_settings().obot_embed_server_key
    return {"Authorization": f"Bearer {key}"} if key else {}


async def _post(client: httpx.AsyncClient, batch: list[str]) -> dict:
    url = f"{get_settings().obot_embed_server_url}/embeddings"
    for attempt in range(RETRIES + 1):
        try:
            async with EMBEDS:
                r = await client.post(
                    url,
                    json={"model": EMBED_MODEL, "input": batch},
                    headers=_headers(),
                    timeout=120,
                )
        except httpx.HTTPError as e:
            status = type(e).__name__
        else:
            if r.status_code == 200:
                return r.json()
            status = r.status_code
            if status not in _RETRY_STATUS:
                break
        log.warning("embedding attempt %d failed: %s", attempt + 1, status)
        if attempt < RETRIES:
            await _sleep(2**attempt)
    raise EmbedError("임베딩 서버 호출에 실패했어요. 잠시 뒤 다시 시도해 주세요")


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


async def embed_chunks(texts: list[str], client: httpx.AsyncClient) -> np.ndarray:
    if not texts:
        return np.zeros((0, EMBED_DIM), dtype=np.float32)
    parts = []
    for start in range(0, len(texts), BATCH):
        batch = texts[start : start + BATCH]
        parts.append(_rows(await _post(client, batch), len(batch)))
    return np.vstack(parts)
