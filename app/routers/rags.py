"""RAG wizard and management endpoints (spec F-04, F-05, F-06, F-07, F-08, F-09, F-10; §7.3)."""

import re
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.auth import current_user, get_owned_rag, require_csrf
from app.db import get_session
from app.documents import storage
from app.documents.service import lock_for_write
from app.errors import ApiError, ErrorRes
from app.github_port import GitHubPort, get_github
from app.models import ApiKey, Bot, Document, PullRequest, Rag, User, new_id
from app.schemas import UtcDatetime
from app.slugs import rename_clashing, slugify, truncate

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
    # serializes mode changes (never 0 or 2 active keys); 409 while a PR job reads the RAG
    await lock_for_write(db, rag)
    if rag.status != "draft":
        raise ApiError(400, "VALIDATION_ERROR", "초안 상태에서만 임베딩 방식을 바꿀 수 있어요")
    await _apply_embedding(db, rag, req)
    await db.commit()
    return EmbeddingRes(embedding_mode=rag.embedding_mode, env_keys=ENV_KEYS[rag.embedding_mode])


DATA_DIR, BOTS_DIR = "obot_rag/data", "obot_rag/bots"
REPO_RE = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
BRANCH_RE = r"^obot/[a-z0-9]+(-[a-z0-9]+)*$"
# git check-ref-format, simplified. Keeps odd values out of GitHub API paths (pydantic's Rust regex
# has no look-ahead, so this runs in a validator).
GIT_REF_BAD = re.compile(r"\.\.|@\{|//|/\.|\.lock$|[./]$|^[-/.]|[\x00-\x20\x7f~^:?*\[\\]")
HEAD_SLUG_MAX = 200


class TargetReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo: str = Field(max_length=200)
    base_branch: str = Field(min_length=1, max_length=255)
    head_branch: str | None = Field(None, pattern=BRANCH_RE, max_length=255)
    auto_router: bool = True

    @field_validator("repo")
    @classmethod
    def _repo(cls, v: str) -> str:
        if not REPO_RE.fullmatch(v) or v.split("/")[1] in (".", ".."):
            raise ValueError("owner/name 형식이어야 해요")
        return v

    @field_validator("base_branch")
    @classmethod
    def _base(cls, v: str) -> str:
        if GIT_REF_BAD.search(v):
            raise ValueError("브랜치 이름이 올바르지 않아요")
        return v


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


def _default_head_branch(name: str | None, rag_id: str) -> str:
    if not name:
        msg = "RAG 이름을 먼저 정하거나 head_branch를 보내 주세요"
        raise ApiError(400, "VALIDATION_ERROR", msg)
    slug = truncate(slugify(name), HEAD_SLUG_MAX) or rag_id.replace("_", "-")
    return f"obot/{slug}"


async def _apply_slug_renames(
    db: AsyncSession, rag: Rag, taken_docs: set[str], taken_bots: set[str]
) -> list[SlugRename]:
    """§5.3: documents auto-rename away from slugs already in the base branch (a draft RAG was
    never merged); bot slugs are user-chosen, so a clash is 409 with a suggestion."""
    docs = list(
        (
            await db.execute(
                select(Document).where(Document.rag_id == rag.rag_id).order_by(Document.created_at)
            )
        ).scalars()
    )
    bots = list((await db.execute(select(Bot).where(Bot.rag_id == rag.rag_id))).scalars())
    renames = rename_clashing(
        docs,
        bots,
        repo_docs=taken_docs,
        repo_bots=taken_bots,
        own_docs={d.slug for d in docs},
        own_bots={b.slug for b in bots},
    )
    return [SlugRename(doc_id=r["doc_id"], from_=r["from"], to=r["to"]) for r in renames]


async def _repo_taken(db: AsyncSession, repo_id: int, rag_id: str) -> bool:
    q = select(Rag.rag_id).where(Rag.target_repo_id == repo_id, Rag.rag_id != rag_id)
    return await db.scalar(q) is not None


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
    if rag.status != "draft":  # cheap pre-check; re-checked under the lock below
        raise ApiError(400, "VALIDATION_ERROR", "초안 상태에서만 대상 레포를 바꿀 수 있어요")
    head = req.head_branch or _default_head_branch(rag.name, rag.rag_id)
    if head == req.base_branch:
        raise ApiError(400, "VALIDATION_ERROR", "head 브랜치는 base 브랜치와 달라야 해요")
    # GitHub reads happen with no row lock and no pooled connection held (they can be slow).
    # Commit, not rollback: this read-only transaction ends either way, but a rollback would expire
    # `user` / `rag`, and a port that reads the user later would fail (MissingGreenlet).
    await db.commit()

    repo = await gh.get_repo(req.repo)
    if repo is None or not repo.can_push:  # 403 before 409: don't reveal other users' repos
        raise ApiError(403, "FORBIDDEN", "이 레포에 쓸 권한이 없어요")
    if not await gh.branch_exists(repo.full_name, req.base_branch):
        raise ApiError(400, "VALIDATION_ERROR", f"브랜치 '{req.base_branch}'를 찾을 수 없어요")
    fastapi_app = await gh.find_fastapi_app(repo.full_name, req.base_branch)
    taken_docs = set(await gh.list_dir(repo.full_name, req.base_branch, DATA_DIR))
    bot_files = await gh.list_dir(repo.full_name, req.base_branch, BOTS_DIR)
    taken_bots = {n.removesuffix(".md") for n in bot_files}

    # reloads the row: status and slugs are current from here on; 409 while a PR job runs
    await lock_for_write(db, rag)
    if rag.status != "draft":
        raise ApiError(400, "VALIDATION_ERROR", "초안 상태에서만 대상 레포를 바꿀 수 있어요")
    if await _repo_taken(db, repo.id, rag.rag_id):
        raise ApiError(409, "CONFLICT", "이 레포는 이미 다른 RAG가 쓰고 있어요")
    renames = await _apply_slug_renames(db, rag, taken_docs, taken_bots)
    auto_router = req.auto_router and fastapi_app is not None
    rag.target = {
        "repo": repo.full_name,
        "base_branch": req.base_branch,
        "head_branch": head,
        "auto_router": auto_router,
        "fastapi_app": fastapi_app,
    }
    rag.target_repo_id = repo.id
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if await _repo_taken(db, repo.id, rag_id):  # another RAG claimed it after our check
            raise ApiError(409, "CONFLICT", "이 레포는 이미 다른 RAG가 쓰고 있어요") from None
        raise
    return TargetRes(
        repo=repo.full_name,
        base_branch=req.base_branch,
        head_branch=head,
        auto_router=auto_router,
        public_repo=not repo.private,
        slug_renames=renames,
    )


# ── RAG management (F-04, F-05, F-07, F-08, F-09; §7.3 #8 #9 #14 #17 #18) ──


async def _check_deletable(db: AsyncSession, rag: Rag, shipped: bool) -> None:
    """§7.3: a shipped RAG may serve a live chatbot, so its bots have to go first."""
    if rag.status == "draft":
        return
    if not shipped:  # quitting the wizard sends a plain DELETE: it must never drop a shipped RAG
        raise ApiError(409, "CONFLICT", "이미 레포에 보낸 데이터예요")
    if await db.scalar(select(Bot.bot_id).where(Bot.rag_id == rag.rag_id).limit(1)):
        raise ApiError(409, "CONFLICT", "이 데이터를 쓰는 봇이 있어요. 봇을 먼저 삭제해 주세요")


@router.delete(
    "/rags/{rag_id}",
    status_code=204,
    summary="Delete a RAG (once shipped, only without bots)",
    responses={404: {"model": ErrorRes}, 409: {"model": ErrorRes}},
)
async def delete_rag(
    rag_id: str,
    shipped: bool = False,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> Response:
    rag = await get_owned_rag(db, rag_id, user)
    await lock_for_write(db, rag)  # 409 while a PR job is building from this RAG
    await _check_deletable(db, rag, shipped)
    await db.delete(rag)
    await db.commit()
    storage.remove_rag(rag_id)
    return Response(status_code=204)


NAME_MAX = 100


async def _free_name(db: AsyncSession, rag: Rag, name: str) -> str:
    """`name`, or the first free `name-2`, `name-3`, … (F-05). Asks the DB for each candidate: its
    collation, not Python, decides which names are equal."""
    candidate, n = name, 1
    while await db.scalar(
        select(Rag.rag_id).where(
            Rag.user_id == rag.user_id, Rag.name == candidate, Rag.rag_id != rag.rag_id
        )
    ):
        n += 1
        candidate = f"{name[: NAME_MAX - len(str(n)) - 1]}-{n}"
    return candidate


class RagPatchReq(BaseModel):
    name: str = Field(min_length=1, max_length=NAME_MAX)


class RagPatchRes(BaseModel):
    rag_id: str
    name: str
    suggested_branch: str


@router.patch(
    "/rags/{rag_id}",
    response_model=RagPatchRes,
    summary="Rename a RAG",
    responses={404: {"model": ErrorRes}, 409: {"model": ErrorRes}},
)
async def patch_rag(
    rag_id: str,
    req: RagPatchReq,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> RagPatchRes:
    rag = await get_owned_rag(db, rag_id, user)
    await keys.lock_rag(db, rag)
    rag.name = await _free_name(db, rag, req.name)
    slug = truncate(slugify(rag.name), HEAD_SLUG_MAX) or rag_id.replace("_", "-")
    suggested_branch = f"obot/{slug}"
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ApiError(409, "CONFLICT", "이미 같은 이름의 RAG가 있어요") from None
    return RagPatchRes(rag_id=rag.rag_id, name=rag.name, suggested_branch=suggested_branch)


class RagListItem(BaseModel):
    rag_id: str
    name: str | None
    document_count: int
    embedding_mode: str
    repo: str | None
    status: str
    pr_number: int | None
    updated_at: UtcDatetime


class RagListRes(BaseModel):
    rag_count: int
    document_count: int
    rags: list[RagListItem]


@router.get(
    "/rags",
    response_model=RagListRes,
    summary="List all RAGs for the current user",
)
async def list_rags(
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> RagListRes:
    rags = list(
        (
            await db.execute(
                select(Rag).where(Rag.user_id == user.user_id).order_by(Rag.created_at.desc())
            )
        ).scalars()
    )
    if not rags:
        return RagListRes(rag_count=0, document_count=0, rags=[])

    rag_ids = [r.rag_id for r in rags]

    # document counts per RAG
    doc_counts_q = (
        await db.execute(
            select(Document.rag_id, func.count(Document.doc_id).label("cnt"))
            .where(Document.rag_id.in_(rag_ids))
            .group_by(Document.rag_id)
        )
    ).all()
    doc_counts: dict[str, int] = {row.rag_id: row.cnt for row in doc_counts_q}

    # latest open/merged PR per RAG
    pr_numbers_q = (
        await db.execute(
            select(PullRequest.rag_id, PullRequest.number)
            .where(
                PullRequest.rag_id.in_(rag_ids),
                PullRequest.status.in_(["open", "merged"]),
                PullRequest.number.isnot(None),
            )
            .order_by(PullRequest.created_at.desc())
        )
    ).all()
    pr_numbers: dict[str, int] = {}
    for row in pr_numbers_q:
        if row.rag_id not in pr_numbers:
            pr_numbers[row.rag_id] = row.number

    total_docs = sum(doc_counts.values())
    items = [
        RagListItem(
            rag_id=r.rag_id,
            name=r.name,
            document_count=doc_counts.get(r.rag_id, 0),
            embedding_mode=r.embedding_mode,
            repo=r.target.get("repo") if r.target else None,
            status=r.status,
            pr_number=pr_numbers.get(r.rag_id),
            updated_at=r.updated_at,
        )
        for r in rags
    ]
    return RagListRes(rag_count=len(rags), document_count=total_docs, rags=items)


class DocDetail(BaseModel):
    doc_id: str
    name: str
    slug: str
    filename: str
    records: int
    changed: bool
    endpoint: str


class PrSummary(BaseModel):
    pr_id: str
    status: str
    number: int | None
    url: str | None
    branch: str


class RagDetailRes(BaseModel):
    rag_id: str
    name: str | None
    documents: list[DocDetail]
    pending_changes: int
    embedding_mode: str
    target: dict[str, Any] | None
    pull_requests: list[PrSummary]


@router.get(
    "/rags/{rag_id}",
    response_model=RagDetailRes,
    summary="Get full RAG detail",
    responses={404: {"model": ErrorRes}},
)
async def get_rag(
    rag_id: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> RagDetailRes:
    rag = await get_owned_rag(db, rag_id, user)
    docs = list(
        (
            await db.execute(
                select(Document).where(Document.rag_id == rag_id).order_by(Document.created_at)
            )
        ).scalars()
    )
    pending = sum(1 for d in docs if d.changed)
    prs = list(
        (
            await db.execute(
                select(PullRequest)
                .where(PullRequest.rag_id == rag_id)
                .order_by(PullRequest.created_at.desc())
            )
        ).scalars()
    )
    return RagDetailRes(
        rag_id=rag.rag_id,
        name=rag.name,
        documents=[
            DocDetail(
                doc_id=d.doc_id,
                name=d.name,
                slug=d.slug,
                filename=d.filename,
                records=d.records,
                changed=d.changed,
                endpoint=f"/obot/rag/{d.slug}/chat",
            )
            for d in docs
        ],
        pending_changes=pending,
        embedding_mode=rag.embedding_mode,
        target=rag.target,
        pull_requests=[
            PrSummary(pr_id=p.pr_id, status=p.status, number=p.number, url=p.url, branch=p.branch)
            for p in prs
        ],
    )


class SummaryDoc(BaseModel):
    name: str
    filename: str
    records: int


class SummaryRes(BaseModel):
    name: str | None
    documents: list[SummaryDoc]
    embedding_mode: str
    target: dict[str, Any] | None
    env_text: str


def _llm_tail(llm_key: str) -> str:
    return (
        f"\nANTHROPIC_API_KEY=\nOPENAI_API_KEY=\nGEMINI_API_KEY=\n{keys.ENV_NAMES['llm']}={llm_key}"
    )


@router.get(
    "/rags/{rag_id}/summary",
    response_model=SummaryRes,
    summary="Env-text summary for the user's .env file",
    responses={404: {"model": ErrorRes}},
)
async def get_rag_summary(
    rag_id: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> SummaryRes:
    rag = await get_owned_rag(db, rag_id, user)
    docs = list((await db.execute(select(Document).where(Document.rag_id == rag_id))).scalars())
    llm = await keys.active_key(db, rag_id, "llm")
    tail = _llm_tail(keys.decrypt(llm) if llm else "")
    if rag.embedding_mode == "obot":
        active = await keys.active_key(db, rag_id)
        key_val = keys.decrypt(active) if active else ""
        env_text = f"{keys.ENV_NAME}={key_val}" + tail
    else:
        model = rag.embedding_model or ""
        env_text = f"EMBED_BASE_URL=\nEMBED_API_KEY=\nEMBED_MODEL={model}" + tail
    return SummaryRes(
        name=rag.name,
        documents=[SummaryDoc(name=d.name, filename=d.filename, records=d.records) for d in docs],
        embedding_mode=rag.embedding_mode,
        target=rag.target,
        env_text=env_text,
    )


class DocRenameReq(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class DocRenameRes(BaseModel):
    doc_id: str
    name: str
    slug: str


@router.patch(
    "/rags/{rag_id}/documents/{doc_id}",
    response_model=DocRenameRes,
    summary="Rename a document display name (slug is immutable per §5.3)",
    responses={404: {"model": ErrorRes}},
)
async def patch_document(
    rag_id: str,
    doc_id: str,
    req: DocRenameReq,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> DocRenameRes:
    rag = await get_owned_rag(db, rag_id, user)
    doc = await db.get(Document, doc_id)
    if doc is None or doc.rag_id != rag.rag_id:
        raise ApiError(404, "NOT_FOUND", "문서를 찾을 수 없어요")
    doc.name = req.name
    await db.commit()
    return DocRenameRes(doc_id=doc.doc_id, name=doc.name, slug=doc.slug)


# ── API key read (F-10; §7.3 #22) ────────────────────────────────────────────


class ApiKeyRes(BaseModel):
    env_name: str
    key: str
    created_at: UtcDatetime


def _key_kind_allowed(rag: Rag, kind: keys.Kind) -> None:
    """The embed key exists only in `obot` embedding mode; the LLM key in either mode (F-10)."""
    if kind == "embed" and rag.embedding_mode != "obot":
        raise ApiError(404, "NOT_FOUND", "OBot 임베딩 모드에서만 임베딩 키를 쓸 수 있어요")


def _key_res(key: ApiKey) -> ApiKeyRes:
    return ApiKeyRes(env_name=key.env_name, key=keys.decrypt(key), created_at=key.created_at)


@router.get(
    "/rags/{rag_id}/api-key",
    response_model=ApiKeyRes,
    summary="Return the active OBot key of a kind (embed: obot mode only)",
    responses={404: {"model": ErrorRes}},
)
async def get_api_key(
    rag_id: str,
    kind: keys.Kind = "embed",
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> ApiKeyRes:
    rag = await get_owned_rag(db, rag_id, user)
    _key_kind_allowed(rag, kind)
    active = await keys.active_key(db, rag_id, kind)
    if active is None:
        raise ApiError(404, "NOT_FOUND", "활성화된 API 키가 없어요")
    return _key_res(active)


@router.post(
    "/rags/{rag_id}/llm-key",
    response_model=ApiKeyRes,
    summary="Issue the RAG's OBot LLM key, or return the active one",
    responses={404: {"model": ErrorRes}},
)
async def issue_llm_key(
    rag_id: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> ApiKeyRes:
    rag = await get_owned_rag(db, rag_id, user)
    await keys.lock_rag(db, rag)  # two clicks must not race to two active keys
    key = await keys.active_key(db, rag_id, "llm") or (await keys.issue_key(db, rag_id, "llm"))[0]
    await db.commit()
    return _key_res(key)


class RotateKeyRes(BaseModel):
    key: str
    revoked_key_prefix: str | None


@router.post(
    "/rags/{rag_id}/api-key/rotate",
    response_model=RotateKeyRes,
    summary="Revoke the active OBot key of a kind and issue a new one (embed: obot mode only)",
    responses={404: {"model": ErrorRes}},
)
async def rotate_api_key(
    rag_id: str,
    kind: keys.Kind = "embed",
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> RotateKeyRes:
    rag = await get_owned_rag(db, rag_id, user)
    await keys.lock_rag(db, rag)  # concurrent rotates must not leave 0 or 2 active keys
    _key_kind_allowed(rag, kind)
    revoked = await keys.revoke_keys(db, rag_id, kind)  # old key stops working at commit (F-10)
    _, raw = await keys.issue_key(db, rag_id, kind)
    await db.commit()
    return RotateKeyRes(key=raw, revoked_key_prefix=revoked[0] if revoked else None)
