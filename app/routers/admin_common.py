"""Shared parts of the admin management endpoints (spec F-20, §7.3 Admin lists)."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, StringConstraints
from sqlalchemy import ColumnElement, Row, Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin, require_csrf
from app.errors import ErrorRes


def admin_router() -> APIRouter:
    return APIRouter(
        prefix="/admin",
        tags=["admin"],
        dependencies=[Depends(require_admin), Depends(require_csrf)],
        responses={401: {"model": ErrorRes}, 403: {"model": ErrorRes}},
    )


class ReasonReq(BaseModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class ListQuery(BaseModel):
    q: str = ""
    limit: int = 50
    offset: int = 0


def list_query(
    q: Annotated[str, Query(max_length=255)] = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0,
) -> ListQuery:
    return ListQuery(q=q.strip(), limit=limit, offset=offset)


def matches(q: str, *columns: ColumnElement[Any]) -> ColumnElement[bool]:
    """Any column contains `q`; `%` and `_` in it are literal characters."""
    return or_(*(c.contains(q, autoescape=True) for c in columns))


async def fetch_page(
    db: AsyncSession, stmt: Select[Any], page: ListQuery
) -> tuple[list[Row[Any]], int]:
    """One page of `stmt` (already ordered, every column uniquely labelled) and the full count."""
    total = await db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = (await db.execute(stmt.limit(page.limit).offset(page.offset))).all()
    return list(rows), total or 0
