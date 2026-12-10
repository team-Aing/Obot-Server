"""RAG wizard endpoints owned by Task 1 (spec F-04, F-06; §7.3 #6 #7 #13)."""

from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.auth import current_user, get_owned_rag, require_csrf
from app.db import get_session
from app.errors import ApiError, ErrorRes
from app.models import Rag, User, new_id

router = APIRouter(
    tags=["rags"],
    dependencies=[Depends(require_csrf)],
    responses={400: {"model": ErrorRes}, 401: {"model": ErrorRes}, 403: {"model": ErrorRes}},
)

# §9.3: env var names the user's service needs per embedding mode
ENV_KEYS = {
    "obot": [keys.ENV_NAME],
    "user": ["EMBED_BASE_URL", "EMBED_API_KEY", "EMBED_MODEL"],
}


class ObotEmbedding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    embedding_mode: Literal["obot"]


class UserEmbedding(BaseModel):
    # extra="forbid": a key field in the body is rejected with 400 (F-04 AC); OBot never sees it
    model_config = ConfigDict(extra="forbid")
    embedding_mode: Literal["user"]
    provider: str = Field(min_length=1, max_length=100)
    model: str = Field(min_length=1, max_length=200)


EmbeddingReq = Annotated[ObotEmbedding | UserEmbedding, Field(discriminator="embedding_mode")]


class RagRes(BaseModel):
    rag_id: str
    status: str
    embedding_mode: str


class EmbeddingRes(BaseModel):
    embedding_mode: str
    env_keys: list[str]


async def _apply_embedding(db: AsyncSession, rag: Rag, req: ObotEmbedding | UserEmbedding) -> None:
    """Set the mode on a locked RAG; `obot` gets a key if it has none, leaving it revokes (F-04)."""
    if isinstance(req, UserEmbedding):
        rag.embedding_provider, rag.embedding_model = req.provider, req.model
        await keys.revoke_keys(db, rag.rag_id)
    else:
        rag.embedding_provider = rag.embedding_model = None
        if await keys.active_key(db, rag.rag_id) is None:
            await keys.issue_key(db, rag.rag_id)
    rag.embedding_mode = req.embedding_mode


@router.post("/rags", status_code=201, response_model=RagRes, summary="Create a draft RAG")
async def create_rag(
    req: Annotated[EmbeddingReq, Body()],
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> RagRes:
    rag = Rag(rag_id=new_id("rag_"), user_id=user.user_id, embedding_mode=req.embedding_mode)
    if isinstance(req, UserEmbedding):
        rag.embedding_provider, rag.embedding_model = req.provider, req.model
    db.add(rag)
    await db.flush()
    if rag.embedding_mode == "obot":
        await keys.issue_key(db, rag.rag_id)  # a new RAG has no keys: no lookup, no lock needed
    await db.commit()
    return RagRes(rag_id=rag.rag_id, status=rag.status, embedding_mode=rag.embedding_mode)


@router.put(
    "/rags/{rag_id}/embedding",
    response_model=EmbeddingRes,
    summary="Change the embedding mode (draft only)",
    responses={404: {"model": ErrorRes}},
)
async def change_embedding(
    rag_id: str,
    req: Annotated[EmbeddingReq, Body()],
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> EmbeddingRes:
    rag = await get_owned_rag(db, rag_id, user)
    await keys.lock_rag(db, rag)  # serializes mode changes: never 0 or 2 active keys
    if rag.status != "draft":
        raise ApiError(400, "VALIDATION_ERROR", "초안 상태에서만 임베딩 방식을 바꿀 수 있어요")
    await _apply_embedding(db, rag, req)
    await db.commit()
    return EmbeddingRes(embedding_mode=rag.embedding_mode, env_keys=ENV_KEYS[rag.embedding_mode])
