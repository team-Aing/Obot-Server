"""Bot CRUD endpoints (spec F-12, F-13; §7.3 #26 #27 #28 #30)."""

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import keys
from app.auth import current_user, get_owned_bot, require_csrf
from app.db import get_session
from app.errors import ApiError, ErrorRes
from app.models import Bot, Document, PullRequest, Rag, User, new_id
from app.schemas import UtcDatetime

router = APIRouter(
    tags=["bots"],
    dependencies=[Depends(require_csrf)],
    responses={401: {"model": ErrorRes}, 404: {"model": ErrorRes}},
)


class BotCreateReq(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    slug: str = Field(min_length=1, max_length=100)
    rag_id: str
    doc_ids: list[str]
    role: str | None = None
    tone: str | None = None
    language: str | None = None
    system_prompt: str = ""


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
    rag = await db.get(Rag, req.rag_id)
    if rag is None or rag.user_id != user.user_id:
        raise ApiError(404, "NOT_FOUND", "RAG를 찾을 수 없어요")

    await keys.lock_rag(db, rag)

    # validate doc_ids belong to this RAG
    if req.doc_ids:
        docs_result = await db.execute(
            select(Document.doc_id).where(
                Document.doc_id.in_(req.doc_ids),
                Document.rag_id == rag.rag_id,
            )
        )
        found_ids = set(docs_result.scalars().all())
        missing = [d for d in req.doc_ids if d not in found_ids]
        if missing:
            raise ApiError(400, "VALIDATION_ERROR", "일부 문서 ID가 이 RAG에 속하지 않아요")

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
    bot = await get_owned_bot(db, bot_id, user)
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


@router.delete("/bots/{bot_id}", status_code=204)
async def delete_bot(
    bot_id: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> Response:
    bot = await get_owned_bot(db, bot_id, user)
    await db.delete(bot)
    await db.commit()
    return Response(status_code=204)
