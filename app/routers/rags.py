"""RAG wizard endpoints owned by Task 1 (spec F-04, F-06; §7.3 #6 #7 #13)."""

from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.auth import current_user, get_owned_rag, require_csrf
from app.db import get_session
from app.errors import ApiError, ErrorRes
from app.github_port import GitHubPort, get_github
from app.models import Bot, Document, Rag, User, new_id
from app.slugs import next_free, slugify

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


DATA_DIR, BOTS_DIR = "obot_rag/data", "obot_rag/bots"
REPO_RE = r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$"
BRANCH_RE = r"^obot/[a-z0-9]+(-[a-z0-9]+)*$"


class TargetReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo: str = Field(pattern=REPO_RE, max_length=200)
    base_branch: str = Field(min_length=1, max_length=255)
    head_branch: str | None = Field(None, pattern=BRANCH_RE, max_length=255)
    auto_router: bool = True


class SlugRename(BaseModel):
    doc_id: str
    to: str
    from_: str = Field(serialization_alias="from")


class TargetRes(BaseModel):
    repo: str
    base_branch: str
    head_branch: str
    auto_router: bool
    public_repo: bool
    slug_renames: list[SlugRename]


def _default_head_branch(rag: Rag) -> str:
    if not rag.name:
        raise ApiError(
            400, "VALIDATION_ERROR", "RAG 이름을 먼저 정하거나 head_branch를 보내 주세요"
        )
    return f"obot/{slugify(rag.name) or rag.rag_id.replace('_', '-')}"


async def _resolve_slug_conflicts(
    db: AsyncSession, gh: GitHubPort, rag: Rag, repo: str, base: str
) -> list[SlugRename]:
    """§5.3: documents auto-rename away from slugs already in the base branch (a draft RAG was
    never merged); bot slugs are user-chosen, so a clash is 409 with a suggestion."""
    taken_docs = set(await gh.list_dir(repo, base, DATA_DIR))
    taken_bots = {n.removesuffix(".md") for n in await gh.list_dir(repo, base, BOTS_DIR)}

    docs = (
        (
            await db.execute(
                select(Document).where(Document.rag_id == rag.rag_id).order_by(Document.created_at)
            )
        )
        .scalars()
        .all()
    )
    own = {d.slug for d in docs}
    renames: list[SlugRename] = []
    for doc in docs:
        if doc.slug in taken_docs:
            new = next_free(doc.slug, taken_docs | own)
            renames.append(SlugRename(doc_id=doc.doc_id, from_=doc.slug, to=new))
            own.add(new)
            doc.slug = new

    bots = (await db.execute(select(Bot).where(Bot.rag_id == rag.rag_id))).scalars().all()
    for bot in bots:
        if bot.slug in taken_bots:
            raise ApiError(
                409,
                "SLUG_CONFLICT",
                f"봇 주소 '{bot.slug}'가 이 레포에 이미 있어요",
                bot_id=bot.bot_id,
                suggested_slug=next_free(bot.slug, taken_bots | {b.slug for b in bots}),
            )
    return renames


@router.put(
    "/rags/{rag_id}/target",
    response_model=TargetRes,
    response_model_by_alias=True,
    summary="Save the target repo and branches (draft only)",
    responses={404: {"model": ErrorRes}, 409: {"model": ErrorRes}, 502: {"model": ErrorRes}},
)
async def save_target(
    rag_id: str,
    req: TargetReq,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    gh: GitHubPort = Depends(get_github),
) -> TargetRes:
    rag = await get_owned_rag(db, rag_id, user)
    if user.github_id is None:  # F-02 AC6: repo steps need a linked GitHub identity
        raise ApiError(403, "FORBIDDEN", "GitHub 계정을 먼저 연결해 주세요")
    await keys.lock_rag(db, rag)  # one target change per RAG at a time
    if rag.status != "draft":
        raise ApiError(400, "VALIDATION_ERROR", "초안 상태에서만 대상 레포를 바꿀 수 있어요")
    head = req.head_branch or _default_head_branch(rag)
    if head == req.base_branch:
        raise ApiError(400, "VALIDATION_ERROR", "head 브랜치는 base 브랜치와 달라야 해요")

    repo = await gh.get_repo(req.repo)
    if repo is None or not repo.can_push:  # 403 before 409: don't reveal other users' repos
        raise ApiError(403, "FORBIDDEN", "이 레포에 쓸 권한이 없어요")
    if not await gh.branch_exists(repo.full_name, req.base_branch):
        raise ApiError(400, "VALIDATION_ERROR", f"브랜치 '{req.base_branch}'를 찾을 수 없어요")
    holder = await db.scalar(
        select(Rag.rag_id).where(Rag.target_repo_id == repo.id, Rag.rag_id != rag.rag_id)
    )
    if holder is not None:
        raise ApiError(409, "CONFLICT", "이 레포는 이미 다른 RAG가 쓰고 있어요")

    fastapi_app = await gh.find_fastapi_app(repo.full_name, req.base_branch)
    renames = await _resolve_slug_conflicts(db, gh, rag, repo.full_name, req.base_branch)
    rag.target = {
        "repo": repo.full_name,
        "base_branch": req.base_branch,
        "head_branch": head,
        "auto_router": req.auto_router and fastapi_app is not None,
        "fastapi_app": fastapi_app,
    }
    rag.target_repo_id = repo.id
    try:
        await db.commit()
    except IntegrityError:  # another RAG took the repo between our check and commit
        await db.rollback()
        raise ApiError(409, "CONFLICT", "이 레포는 이미 다른 RAG가 쓰고 있어요") from None
    return TargetRes(
        repo=repo.full_name,
        base_branch=req.base_branch,
        head_branch=head,
        auto_router=rag.target["auto_router"],
        public_repo=not repo.private,
        slug_renames=renames,
    )
