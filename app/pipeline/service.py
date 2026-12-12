"""`POST /rags/{id}/pull-requests` use case (spec F-07, §5.2, §5.3): validate, pick the branch,
and create (or reuse) the PR row in `creating`. The job itself lives in `app.pipeline.job`.

GitHub reads run first, with no row lock held; every rule is then (re)checked under
`keys.lock_rag`, which also blocks document writes until the job finishes (`lock_for_write`)."""

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.config import get_settings
from app.errors import ApiError
from app.github_port import GitHubPort
from app.models import Bot, Document, PullRequest, Rag, User, new_id
from app.routers.rags import BOTS_DIR, BRANCH_RE, DATA_DIR
from app.slugs import SLUG_RE, next_free, rename_clashing

DEFAULT_TONE, DEFAULT_LANGUAGE = "friendly", "ko"  # F-11 defaults
STEPS = ("organize_documents", "build_index", "commit_branch", "open_pr")
BRANCH_MAX = 255


class PrCreateReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["create", "update", "bot"]
    bot_id: str | None = None
    head_branch: str | None = Field(None, pattern=BRANCH_RE, max_length=BRANCH_MAX)
    confirm_public: bool = False

    @model_validator(mode="after")
    def _shape(self):
        if (self.type == "bot") != (self.bot_id is not None):
            raise ValueError("bot_id는 type이 bot일 때만, 그리고 반드시 보내야 해요")
        if self.head_branch is not None and self.type != "create":
            raise ValueError("head_branch는 type이 create일 때만 보낼 수 있어요")
        return self


@dataclass
class Changes:
    docs: list[Document]
    bots: list[Bot]
    removed_slugs: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.docs or self.bots or self.removed_slugs)


@dataclass
class Enqueued:
    pr_id: str
    branch: str
    slug_renames: list[dict[str, str]]


def _bad(message: str, **extra) -> ApiError:
    return ApiError(400, "VALIDATION_ERROR", message, **extra)


async def rag_docs(db: AsyncSession, rag_id: str) -> list[Document]:
    q = select(Document).where(Document.rag_id == rag_id).order_by(Document.created_at)
    return list((await db.execute(q)).scalars())


async def rag_bots(db: AsyncSession, rag_id: str) -> list[Bot]:
    q = select(Bot).where(Bot.rag_id == rag_id).order_by(Bot.created_at)
    return list((await db.execute(q)).scalars())


async def select_changes(db: AsyncSession, rag: Rag, pr_type: str, bot_id: str | None) -> Changes:
    """What a PR of `pr_type` carries. The job calls this again; document writes are blocked
    while a PR is `creating`, so both calls see the same rows."""
    if pr_type == "bot":
        bots = [b for b in await rag_bots(db, rag.rag_id) if b.bot_id == bot_id]
        if not bots:
            raise ApiError(404, "NOT_FOUND", "봇을 찾을 수 없어요")
        return Changes([], [b for b in bots if b.status in ("draft", "modified")])
    docs = await rag_docs(db, rag.rag_id)
    bots = await rag_bots(db, rag.rag_id)
    if pr_type == "create":
        return Changes(docs, [b for b in bots if b.status == "draft"])
    return Changes(
        [d for d in docs if d.changed or not d.shipped],
        [b for b in bots if b.status in ("draft", "modified")],
        list(rag.deleted_slugs or []),
    )


def check_bots(bots: list[Bot], docs_by_id: dict[str, Document], require_shipped: bool) -> None:
    """Every bot a PR ships must render: 400 BOT_INVALID for a bad slug or no (existing, and for
    a bot PR shipped) documents. Null tone/language get defaults at render time (job)."""
    invalid = []
    for bot in bots:
        docs = [docs_by_id.get(d) for d in bot.doc_ids or []]
        if (
            not SLUG_RE.fullmatch(bot.slug)
            or not docs
            or None in docs
            or (require_shipped and not all(d.shipped for d in docs))
        ):
            invalid.append({"bot_id": bot.bot_id, "name": bot.name})
    if invalid:
        raise ApiError(400, "BOT_INVALID", "PR에 넣을 수 없는 봇이 있어요", bots=invalid)


def _check_type(pr_type: str, prs: list[PullRequest]) -> PullRequest | None:
    """Returns the open PR to push to, if any (§5.2: one OBot PR per RAG)."""
    statuses = {p.status for p in prs}
    if "creating" in statuses:
        raise ApiError(409, "CONFLICT", "이 RAG의 PR을 만드는 중이에요")
    merged = "merged" in statuses
    open_pr = next((p for p in prs if p.status == "open"), None)
    if pr_type == "create" and (merged or open_pr):
        raise _bad("이미 PR을 보낸 RAG예요. 변경 사항은 update로 보내 주세요")
    if pr_type == "bot" and not merged:
        raise _bad("봇 PR은 RAG가 머지된 뒤에 만들 수 있어요")
    if pr_type == "update" and not (merged or open_pr):
        raise _bad("아직 PR이 없어요. 먼저 create로 보내 주세요")
    return open_pr


def _check_documents(docs: list[Document]) -> None:
    if not docs:
        raise _bad("문서를 먼저 올려 주세요")
    bad = [d for d in docs if d.status != "ok"]
    if bad:
        raise _bad(
            "처리 중이거나 오류가 난 문서가 있어요",
            documents=[{"doc_id": d.doc_id, "status": d.status} for d in bad],
        )


def _pick_branch(
    req: PrCreateReq,
    rag: Rag,
    prs: list[PullRequest],
    open_pr: PullRequest | None,
    remote: set[str],
) -> str:
    """§7.3: push to the open PR; a retry reuses its failed branch; after a merged/closed PR the
    next one gets a free suffix; otherwise a branch nobody owns, else 409 BRANCH_EXISTS."""
    if open_pr is not None:
        return open_pr.branch
    latest = max(prs, key=lambda p: p.created_at, default=None)
    if req.head_branch is None and latest is not None and latest.status == "failed":
        return latest.branch  # commits on top of its own branch
    retry = {p.branch for p in prs if p.status == "failed"}
    taken = (remote - retry) | {p.branch for p in prs if p.status in ("merged", "closed")}
    head = req.head_branch or rag.target["head_branch"]
    if req.head_branch is None and latest is not None:  # the last PR was merged or closed
        return next_free(head, taken | retry, BRANCH_MAX)
    if head in taken:
        raise ApiError(
            409,
            "BRANCH_EXISTS",
            f"브랜치 '{head}'가 이미 있어요",
            suggested_branch=next_free(head, taken | retry, BRANCH_MAX),
        )
    if req.head_branch:
        rag.target = {**rag.target, "head_branch": head}
    return head


async def enqueue_pr(
    db: AsyncSession, rag: Rag, user: User, req: PrCreateReq, gh: GitHubPort
) -> Enqueued:
    if not rag.target:
        raise _bad("대상 레포를 먼저 정해 주세요")
    if user.github_id is None:
        raise ApiError(403, "FORBIDDEN", "GitHub 계정을 먼저 연결해 주세요")
    if rag.embedding_mode == "obot" and req.type != "bot":
        if not get_settings().obot_embed_server_url:
            raise ApiError(503, "EMBED_UNAVAILABLE", "OBot 임베딩 서버가 아직 준비되지 않았어요")
    full_name, base = rag.target["repo"], rag.target["base_branch"]
    await db.commit()  # no transaction or row lock held during GitHub calls

    repo = await gh.get_repo(full_name)
    if repo is None or not repo.can_push:
        raise ApiError(403, "FORBIDDEN", "이 레포에 쓸 권한이 없어요")
    remote = set(await gh.list_branches(full_name))
    repo_docs = set(await gh.list_dir(full_name, base, DATA_DIR))
    repo_bots = {n.removesuffix(".md") for n in await gh.list_dir(full_name, base, BOTS_DIR)}

    await keys.lock_rag(db, rag)
    if not rag.target or (rag.target["repo"], rag.target["base_branch"]) != (full_name, base):
        raise ApiError(409, "CONFLICT", "대상 레포가 바뀌었어요. 다시 시도해 주세요")
    prs = list(
        (await db.execute(select(PullRequest).where(PullRequest.rag_id == rag.rag_id))).scalars()
    )
    open_pr = _check_type(req.type, prs)
    all_docs = await rag_docs(db, rag.rag_id)
    if req.type != "bot":
        _check_documents(all_docs)
    changes = await select_changes(db, rag, req.type, req.bot_id)
    if changes.empty:
        raise _bad("PR로 보낼 변경 사항이 없어요")
    check_bots(changes.bots, {d.doc_id: d for d in all_docs}, require_shipped=req.type == "bot")
    if not repo.private and not req.confirm_public:
        raise _bad(
            "공개 레포에는 문서 내용이 그대로 공개돼요. 확인 후 다시 보내 주세요", public_repo=True
        )

    all_bots = await rag_bots(db, rag.rag_id)
    renames = rename_clashing(
        [d for d in changes.docs if not d.shipped],
        [b for b in changes.bots if b.status == "draft"],
        repo_docs=repo_docs - {d.slug for d in all_docs if d.shipped},
        repo_bots=repo_bots - {b.slug for b in all_bots if b.status != "draft"},
        own_docs={d.slug for d in all_docs},
        own_bots={b.slug for b in all_bots},
    )
    branch = _pick_branch(req, rag, prs, open_pr, remote)
    progress = {"step": STEPS[2] if req.type == "bot" else STEPS[0], "done": 0, "total": 4}
    if open_pr is not None:
        pr = open_pr  # the job reads what to ship from type/bot_id
        pr.type, pr.bot_id = req.type, req.bot_id
        pr.status, pr.progress, pr.error = "creating", progress, None
    else:
        pr = PullRequest(
            pr_id=new_id("pr_"),
            rag_id=rag.rag_id,
            type=req.type,
            bot_id=req.bot_id,
            status="creating",
            branch=branch,
            progress=progress,
            files=[],
            doc_ids=[],
            bot_ids=[],
        )
        db.add(pr)
    await db.commit()
    return Enqueued(pr.pr_id, branch, renames)
