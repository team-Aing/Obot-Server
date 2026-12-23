"""Bot CRUD endpoints (spec F-12, F-13; §7.3 #26 #27 #28 #30)."""

from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.auth import current_user, get_owned_bot, get_owned_rag, require_csrf
from app.db import get_session
from app.documents import storage
from app.documents.service import lock_for_write
from app.errors import ApiError, ErrorRes
from app.http import shared_http
from app.models import Bot, Document, PullRequest, Rag, User, new_id
from app.pipeline import bot_prompt
from app.pipeline.claude_fill import LlmError
from app.schemas import UtcDatetime
from app.slugs import SLUG_MAX, SLUG_RE
from app.templating import KEY_LIKE

router = APIRouter(
    tags=["bots"],
    dependencies=[Depends(require_csrf)],
    responses={401: {"model": ErrorRes}, 404: {"model": ErrorRes}},
)


async def _rag_docs(db: AsyncSession, rag: Rag, doc_ids: list[str]) -> list[Document]:
    """The documents of `doc_ids`, in request order; any not in `rag` → 400 (F-12)."""
    if not doc_ids:
        return []
    if len(doc_ids) != len(set(doc_ids)):
        raise ApiError(400, "VALIDATION_ERROR", "문서 ID가 중복됐어요")
    q = select(Document).where(Document.doc_id.in_(doc_ids), Document.rag_id == rag.rag_id)
    found = {d.doc_id: d for d in (await db.execute(q)).scalars()}
    if any(d not in found for d in doc_ids):
        raise ApiError(400, "VALIDATION_ERROR", "일부 문서 ID가 이 RAG에 속하지 않아요")
    return [found[d] for d in doc_ids]


MAX_PROMPT_CHARS = 10_000  # user-edited prompts; Claude drafts stop at bot_prompt.MAX_CHARS


def _no_secret(v: str) -> str:
    if KEY_LIKE.search(v):  # the prompt is committed to the user's repo (§9)
        raise ValueError("system_prompt에 API 키처럼 보이는 값이 있어요")
    return v


# Checked on input, not first at PR time: these values become repo paths and bot.md front matter
Tone = Literal["friendly", "polite", "concise"]  # F-11
Language = Annotated[str, Field(pattern=r"^[A-Za-z]{2,8}(-[A-Za-z0-9]{1,8})*$", max_length=32)]
BotSlug = Annotated[str, Field(pattern=f"^{SLUG_RE.pattern}$", max_length=SLUG_MAX)]
Prompt = Annotated[str, Field(max_length=MAX_PROMPT_CHARS), AfterValidator(_no_secret)]


class PromptDraftReq(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    rag_id: str
    doc_ids: list[str] = Field(max_length=50)
    role: str = Field(default="", max_length=1000)
    tone: Tone = "friendly"
    language: Language = "ko"


class PromptDraftRes(BaseModel):
    system_prompt: str


# shortcut: per-process set (one worker, F-17); one draft in flight per user bounds Claude spend
_drafting: set[str] = set()


@router.post(
    "/bots/prompt-draft",
    response_model=PromptDraftRes,
    summary="Draft a bot system prompt with Claude",
    responses={400: {"model": ErrorRes}, 429: {"model": ErrorRes}, 502: {"model": ErrorRes}},
)
async def draft_prompt(
    req: PromptDraftReq,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    client: httpx.AsyncClient = Depends(shared_http),
) -> PromptDraftRes:
    if user.user_id in _drafting:
        raise ApiError(429, "RATE_LIMITED", "이미 초안을 만들고 있어요. 잠시만 기다려 주세요")
    _drafting.add(user.user_id)  # no await since the check: atomic under asyncio
    try:
        rag = await get_owned_rag(db, req.rag_id, user)
        docs = [(d.name, d.fields or []) for d in await _rag_docs(db, rag, req.doc_ids)]
        await db.commit()  # give the connection back while Claude writes
        text = await bot_prompt.draft(req.name, req.role, req.tone, req.language, docs, client)
    except LlmError as e:
        raise ApiError(502, "LLM_ERROR", str(e)) from None
    finally:
        _drafting.discard(user.user_id)
    return PromptDraftRes(system_prompt=text)


class BotCreateReq(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    slug: BotSlug
    rag_id: str
    doc_ids: list[str]
    role: str | None = Field(default=None, max_length=1000)
    tone: Tone | None = None
    language: Language | None = None
    system_prompt: Prompt = ""


class BotCreateRes(BaseModel):
    bot_id: str
    name: str
    slug: str
    status: str
    endpoint: str


@router.post(
    "/bots",
    status_code=201,
    response_model=BotCreateRes,
    responses={400: {"model": ErrorRes}, 409: {"model": ErrorRes}},
)
async def create_bot(
    req: BotCreateReq,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> BotCreateRes:
    rag = await get_owned_rag(db, req.rag_id, user)
    await keys.lock_rag(db, rag)  # before the user row, like uploads and the failure log
    if user.role != "admin":
        await db.execute(select(User).where(User.user_id == user.user_id).with_for_update())
        bot_count = await db.scalar(
            select(func.count()).select_from(Bot).where(Bot.user_id == user.user_id)
        )
        if bot_count >= 3:
            raise ApiError(409, "BOT_LIMIT", "봇은 최대 3개까지 만들 수 있어요")

    await _rag_docs(db, rag, req.doc_ids)

    bot = Bot(
        bot_id=new_id("bot_"),
        user_id=user.user_id,
        rag_id=rag.rag_id,
        name=req.name,
        slug=req.slug,
        doc_ids=req.doc_ids,
        role=req.role,
        tone=req.tone,
        language=req.language,
        system_prompt=req.system_prompt,
        status="draft",
    )
    db.add(bot)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ApiError(409, "CONFLICT", "이미 같은 주소의 봇이 있어요") from None
    return BotCreateRes(
        bot_id=bot.bot_id,
        name=bot.name,
        slug=bot.slug,
        status=bot.status,
        endpoint=f"/obot/bots/{bot.slug}/chat",
    )


class BotListItem(BaseModel):
    bot_id: str
    name: str
    slug: str
    rag_name: str | None
    documents: list[str]
    repo: str | None
    status: str
    pr_number: int | None
    endpoint: str


class BotListRes(BaseModel):
    pending_count: int
    bots: list[BotListItem]


@router.get("/bots", response_model=BotListRes)
async def list_bots(
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> BotListRes:
    bots = list(
        (
            await db.execute(
                select(Bot).where(Bot.user_id == user.user_id).order_by(Bot.created_at.desc())
            )
        ).scalars()
    )
    if not bots:
        return BotListRes(pending_count=0, bots=[])

    pending_count = sum(1 for b in bots if b.status in {"draft", "modified"})

    # load RAGs for all bots (deduplicated)
    rag_ids = list({b.rag_id for b in bots})
    rags_result = await db.execute(select(Rag).where(Rag.rag_id.in_(rag_ids)))
    rag_map: dict[str, Rag] = {r.rag_id: r for r in rags_result.scalars()}

    # load documents referenced by any bot
    all_doc_ids: list[str] = []
    for b in bots:
        all_doc_ids.extend(b.doc_ids or [])
    doc_map: dict[str, str] = {}
    if all_doc_ids:
        docs_result = await db.execute(
            select(Document.doc_id, Document.name).where(Document.doc_id.in_(all_doc_ids))
        )
        doc_map = {row.doc_id: row.name for row in docs_result.all()}

    # find latest open/merged PR number per bot (via bot_ids JSON)
    prs_result = await db.execute(
        select(PullRequest)
        .where(
            PullRequest.rag_id.in_(rag_ids),
            PullRequest.status.in_(["open", "merged"]),
            PullRequest.number.isnot(None),
        )
        .order_by(PullRequest.created_at.desc())
    )
    prs = prs_result.scalars().all()
    bot_pr_numbers: dict[str, int] = {}
    for pr in prs:
        for bid in pr.bot_ids or []:
            if bid not in bot_pr_numbers:
                bot_pr_numbers[bid] = pr.number  # type: ignore[assignment]

    items = []
    for b in bots:
        rag = rag_map.get(b.rag_id)
        items.append(
            BotListItem(
                bot_id=b.bot_id,
                name=b.name,
                slug=b.slug,
                rag_name=rag.name if rag else None,
                documents=[doc_map[d] for d in (b.doc_ids or []) if d in doc_map],
                repo=rag.target.get("repo") if rag and rag.target else None,
                status=b.status,
                pr_number=bot_pr_numbers.get(b.bot_id),
                endpoint=f"/obot/bots/{b.slug}/chat",
            )
        )
    return BotListRes(pending_count=pending_count, bots=items)


class BotDetailRes(BaseModel):
    bot_id: str
    name: str
    slug: str
    rag_id: str
    doc_ids: list[str]
    role: str | None
    tone: str | None
    language: str | None
    system_prompt: str
    status: str
    updated_at: UtcDatetime


@router.get("/bots/{bot_id}", response_model=BotDetailRes)
async def get_bot(
    bot_id: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> BotDetailRes:
    return _detail(await get_owned_bot(db, bot_id, user))


def _detail(bot: Bot) -> BotDetailRes:
    return BotDetailRes(
        bot_id=bot.bot_id,
        name=bot.name,
        slug=bot.slug,
        rag_id=bot.rag_id,
        doc_ids=bot.doc_ids or [],
        role=bot.role,
        tone=bot.tone,
        language=bot.language,
        system_prompt=bot.system_prompt,
        status=bot.status,
        updated_at=bot.updated_at,
    )


NOT_NULL = ("name", "doc_ids", "system_prompt")  # nullable columns may be cleared, these not


async def _lock_bot_rag(db: AsyncSession, bot: Bot) -> Rag:
    """The bot's RAG under the write lock (409 while its PR is being built)."""
    rag = await db.get(Rag, bot.rag_id)
    if rag is None:  # deleted meanwhile, and the bot with it (cascade)
        raise ApiError(404, "NOT_FOUND", "봇을 찾을 수 없어요")
    await lock_for_write(db, rag)
    return rag


class BotPatchReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=100)
    doc_ids: list[str] | None = Field(default=None, min_length=1, max_length=50)
    role: str | None = Field(default=None, max_length=1000)
    tone: Tone | None = None
    language: Language | None = None
    system_prompt: Prompt | None = None

    @model_validator(mode="after")
    def _required_stay_set(self):
        if any(f in self.model_fields_set and getattr(self, f) is None for f in NOT_NULL):
            raise ValueError("name, doc_ids, system_prompt는 비울 수 없어요")
        return self


@router.patch(
    "/bots/{bot_id}",
    response_model=BotDetailRes,
    summary="Edit a bot (partial); a shipped bot becomes modified",
    responses={400: {"model": ErrorRes}, 409: {"model": ErrorRes}},
)
async def patch_bot(
    bot_id: str,
    req: BotPatchReq,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> BotDetailRes:
    bot = await get_owned_bot(db, bot_id, user)
    rag = await _lock_bot_rag(db, bot)  # 409 while a PR job is reading this RAG's bots
    await db.refresh(bot)  # a job may have shipped it (draft → pr_open) before we got the lock
    sent = req.model_dump(exclude_unset=True)
    changes = {f: v for f, v in sent.items() if getattr(bot, f) != v}  # re-saves mark nothing
    if "doc_ids" in changes:
        await _rag_docs(db, rag, changes["doc_ids"])
    for field, value in changes.items():
        setattr(bot, field, value)
    if changes and bot.status != "draft":  # draft = never shipped: nothing to mark (§5.2)
        bot.status = "modified"
    await db.commit()
    await db.refresh(bot)
    return _detail(bot)


@router.delete("/bots/{bot_id}", status_code=204)
async def delete_bot(
    bot_id: str,
    with_data: bool = False,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> Response:
    bot = await get_owned_bot(db, bot_id, user)
    rag = await _lock_bot_rag(db, bot)  # 409 while a PR job ships it
    others = select(Bot.bot_id).where(Bot.rag_id == rag.rag_id, Bot.bot_id != bot_id).limit(1)
    last = await db.scalar(others) is None
    if last and not with_data:  # a stale page told the user that the data stays
        msg = "이 데이터를 쓰는 마지막 봇이라 데이터도 함께 지워져요. 새로고침한 뒤 확인해 주세요"
        raise ApiError(409, "CONFLICT", msg)
    await db.delete(rag if last else bot)  # F-13: the last bot takes its RAG along (cascade)
    await db.commit()
    if last:
        storage.remove_rag(rag.rag_id)
    return Response(status_code=204)
