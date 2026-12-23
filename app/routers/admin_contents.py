"""Bots and RAGs: list, delete (#50-52), spec F-20."""

from typing import Annotated, Literal

from fastapi import Depends, Query, Response
from pydantic import BaseModel
from sqlalchemy import func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app import moderation
from app.auth import require_admin
from app.db import get_session
from app.errors import ErrorRes
from app.models import Bot, Document, Rag, User
from app.routers.admin import user_label
from app.routers.admin_common import ListQuery, admin_router, fetch_page, matches
from app.schemas import UtcDatetime

router = admin_router()


class ContentItem(BaseModel):
    type: Literal["bot", "rag"]
    id: str
    name: str | None  # drafts get a name at wizard ② (F-05)
    user: str
    rag_name: str | None
    document_count: int
    bot_count: int
    status: str
    deletes_data: bool
    created_at: UtcDatetime


class ContentsRes(BaseModel):
    items: list[ContentItem]
    total: int


@router.get("/contents", response_model=ContentsRes, summary="Bots and RAGs of every user")
async def list_contents(
    type: Annotated[Literal["all", "bot", "rag"], Query()] = "all",
    page: ListQuery = Depends(),
    db: AsyncSession = Depends(get_session),
) -> ContentsRes:
    item = union_all(
        select(
            literal("bot").label("type"),
            Bot.bot_id.label("id"),
            Bot.name,
            Bot.user_id,
            Bot.rag_id,
            Bot.status,
            Bot.created_at,
        ),
        select(
            literal("rag"),
            Rag.rag_id,
            Rag.name,
            Rag.user_id,
            Rag.rag_id,
            Rag.status,
            Rag.created_at,
        ),
    ).subquery("item")
    doc_count = (
        select(func.count()).where(Document.rag_id == Rag.rag_id).correlate(Rag).scalar_subquery()
    )
    bot_count = (
        select(func.count()).where(Bot.rag_id == Rag.rag_id).correlate(Rag).scalar_subquery()
    )
    stmt = (
        select(
            item.c.type,
            item.c.id,
            item.c.name,
            user_label().label("user"),
            Rag.name.label("rag_name"),
            doc_count.label("document_count"),
            bot_count.label("bot_count"),
            item.c.status,
            item.c.created_at,
        )
        .join(Rag, Rag.rag_id == item.c.rag_id)
        .join(User, User.user_id == item.c.user_id)
        .where(matches(page.q, item.c.name, User.github_login, User.name, Rag.name))
        .order_by(item.c.created_at.desc(), item.c.id)
    )
    if type != "all":
        stmt = stmt.where(item.c.type == type)
    rows, total = await fetch_page(db, stmt, page)
    return ContentsRes(
        items=[
            ContentItem(**r._mapping, deletes_data=r.type == "bot" and r.bot_count == 1)
            for r in rows
        ],
        total=total,
    )


@router.delete(
    "/bots/{bot_id}",
    status_code=204,
    summary="Delete any user's bot",
    responses={404: {"model": ErrorRes}, 409: {"model": ErrorRes}},
)
async def delete_bot(
    bot_id: str,
    with_data: bool = False,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_session),
) -> Response:
    await moderation.admin_delete_bot(db, admin, bot_id, with_data)
    return Response(status_code=204)


@router.delete(
    "/rags/{rag_id}",
    status_code=204,
    summary="Delete any user's RAG",
    responses={404: {"model": ErrorRes}, 409: {"model": ErrorRes}},
)
async def delete_rag(
    rag_id: str,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_session),
) -> Response:
    await moderation.admin_delete_rag(db, admin, rag_id)
    return Response(status_code=204)
