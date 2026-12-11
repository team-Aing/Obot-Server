"""Chat endpoints over the generated documents and bots. Indexes load when this is imported."""

import logging
import threading
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import embed_client, generator, llm, query_router, sql_agent, store
from .loader import IndexLoadError, load_bots, load_docs
from .retriever import BM25, search

log = logging.getLogger("obot_rag")
_BASE = Path(__file__).parent

DOCS = load_docs(_BASE)
BOTS = load_bots(_BASE)
for _bot in BOTS.values():
    _missing = [s for s in _bot.documents if s not in DOCS]
    if _missing or not _bot.documents:
        raise IndexLoadError(
            f"bots/{_bot.slug}.md: unknown documents {', '.join(_missing) or '(none listed)'}"
        )
INDEXES = {slug: store.open_index(doc) for slug, doc in DOCS.items()}
BM25S = {slug: BM25([c["text"] for c in doc.chunks]) for slug, doc in DOCS.items()}

_dbs = {}
_db_lock = threading.Lock()
_retry_lock = threading.Lock()

router = APIRouter()


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=1000)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    history: list[Turn] = Field(default_factory=list, max_length=20)
    top_k: int | None = Field(default=None, ge=1, le=20)


def _db(key: tuple, docs: list) -> sql_agent.Database:
    with _db_lock:
        if key not in _dbs:
            _dbs[key] = sql_agent.Database(docs)
        return _dbs[key]


def _require_ready(docs: list) -> None:
    for doc in docs:
        index = INDEXES[doc.slug]
        if index.ready.is_set():
            continue
        if index.missing_config:  # an unset variable needs a restart, not a retry
            raise HTTPException(503, index.error)
        with _retry_lock:  # log each build failure once, then restart the build
            if index.error:
                log.warning("obot_rag: %s: embedding index build failed: %s", doc.slug, index.error)
            store.ensure_building(index, doc)
        raise HTTPException(503, "obot index is warming up")


def _chat(key: tuple, docs: list, system: str, req: ChatRequest) -> dict:
    _require_ready(docs)
    try:
        model = llm.create(docs[0].config)  # bots use the first listed document's config
    except llm.LLMError as e:
        raise HTTPException(503, str(e)) from None
    history = [t.model_dump() for t in req.history]
    try:
        if query_router.route(model, req.message, docs) == "aggregate":
            result = sql_agent.query(model, req.message, _db(key, docs))
            if result is not None:
                sql, rows = result
                text = generator.sql_answer(model, system, req.message, sql, rows, history)
                return {"answer": text, "sources": []}
        top_k = req.top_k or max(int(d.config.get("default_top_k") or 5) for d in docs)
        trio = [(d, INDEXES[d.slug], BM25S[d.slug]) for d in docs]
        hits = search(trio, req.message, top_k)
        text = generator.answer(model, system, req.message, hits, DOCS, history)
    except llm.LLMError:
        raise HTTPException(502, "answer LLM request failed") from None
    except embed_client.MissingEmbeddingConfig as e:  # names the variable, never its value
        raise HTTPException(503, str(e)) from None
    except embed_client.EmbeddingError:
        raise HTTPException(502, "embedding request failed") from None
    except IndexLoadError as e:  # query dim differs from the index (messages are key-free)
        raise HTTPException(503, str(e)) from None
    sources = [
        {
            "document": DOCS[h.doc_slug].config.get("document"),
            "record_id": h.record_id,
            "score": h.score,
        }
        for h in hits
    ]
    return {"answer": text, "sources": sources}


@router.post("/obot/rag/{doc_slug}/chat")
def rag_chat(doc_slug: str, req: ChatRequest) -> dict:
    doc = DOCS.get(doc_slug)
    if doc is None:
        raise HTTPException(404, "unknown document")
    return _chat(("rag", doc_slug), [doc], doc.prompt, req)


@router.post("/obot/bots/{bot_slug}/chat")
def bot_chat(bot_slug: str, req: ChatRequest) -> dict:
    bot = BOTS.get(bot_slug)
    if bot is None:
        raise HTTPException(404, "unknown bot")
    docs = [DOCS[s] for s in bot.documents]
    return _chat(("bot", bot_slug), docs, bot.system_prompt, req)


@router.get("/obot/health")
def health() -> dict:
    modes = {d.manifest["embedding_mode"] for d in DOCS.values()}
    return {
        "status": "ok",
        "embedding_key": bool(modes) and all(embed_client.embedding_key_set(m) for m in modes),
        "llm": llm.provider_name(),
        "rags": sorted(DOCS),
        "bots": sorted(BOTS),
    }
