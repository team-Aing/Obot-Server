"""Admin dashboard (spec F-16, §7.3 #31 #32). Admin only; others get 403."""

from datetime import datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.auth import require_admin
from app.db import Base, get_session
from app.errors import ErrorRes
from app.models import Bot, Document, PullRequest, Rag, UsageRecord, User, utcnow
from app.schemas import UtcDatetime

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
    responses={401: {"model": ErrorRes}, 403: {"model": ErrorRes}},
)

Period = Literal["7d", "30d", "all"]
PERIOD_DAYS = {"7d": 7, "30d": 30}


class StatsRes(BaseModel):
    period: Period
    users: int
    rags: int
    documents: int
    bots: int
    pull_requests: int
    embedding_tokens: int


class RecentRag(BaseModel):
    name: str | None  # drafts get a name at wizard ② (F-05)
    user: str
    document_count: int
    embedding_mode: str
    created_at: UtcDatetime


class RecentBot(BaseModel):
    name: str
    user: str
    rag_name: str | None
    created_at: UtcDatetime


class RecentRes(BaseModel):
    rags: list[RecentRag]
    bots: list[RecentBot]


def _user_label() -> ColumnElement[str]:
    # DataGSM-only accounts have no GitHub login
    return func.coalesce(User.github_login, User.name)


@router.get("/stats", response_model=StatsRes, summary="Counts created in the period")
async def stats(
    period: Annotated[Period, Query()] = "30d",
    db: AsyncSession = Depends(get_session),
) -> StatsRes:
    since: datetime | None = (
        utcnow() - timedelta(days=PERIOD_DAYS[period]) if period in PERIOD_DAYS else None
    )

    async def count(model: type[Base], column: InstrumentedAttribute[datetime]) -> int:
        q = select(func.count()).select_from(model)
        if since is not None:
            q = q.where(column >= since)
        return (await db.execute(q)).scalar_one()

    tokens = select(func.coalesce(func.sum(UsageRecord.tokens), 0))
    if since is not None:
        # usage is per day: 7d = the last 7 calendar days including today
        tokens = tokens.where(UsageRecord.day > since.date())

    return StatsRes(
        period=period,
        users=await count(User, User.created_at),
        rags=await count(Rag, Rag.created_at),
        documents=await count(Document, Document.created_at),
        bots=await count(Bot, Bot.created_at),
        pull_requests=await count(PullRequest, PullRequest.created_at),
        embedding_tokens=int((await db.execute(tokens)).scalar_one()),
    )


@router.get("/recent", response_model=RecentRes, summary="Most recent RAGs and bots")
async def recent(
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
    db: AsyncSession = Depends(get_session),
) -> RecentRes:
    doc_count = (
        select(func.count()).where(Document.rag_id == Rag.rag_id).correlate(Rag).scalar_subquery()
    )
    rag_rows = await db.execute(
        select(Rag.name, _user_label(), doc_count, Rag.embedding_mode, Rag.created_at)
        .join(User, User.user_id == Rag.user_id)
        .order_by(Rag.created_at.desc(), Rag.rag_id)
        .limit(limit)
    )
    bot_rows = await db.execute(
        select(Bot.name, _user_label(), Rag.name, Bot.created_at)
        .join(User, User.user_id == Bot.user_id)
        .join(Rag, Rag.rag_id == Bot.rag_id)
        .order_by(Bot.created_at.desc(), Bot.bot_id)
        .limit(limit)
    )
    return RecentRes(
        rags=[
            RecentRag(name=n, user=u, document_count=c, embedding_mode=m, created_at=t)
            for n, u, c, m, t in rag_rows
        ],
        bots=[RecentBot(name=n, user=u, rag_name=r, created_at=t) for n, u, r, t in bot_rows],
    )
