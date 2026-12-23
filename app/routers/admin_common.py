"""Shared parts of the admin management endpoints (spec F-20, §7.3 Admin lists)."""

from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, StringConstraints
from sqlalchemy import ColumnElement, Row, Select, func, or_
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


@dataclass
class ListQuery:
    q: Annotated[str, Query(max_length=255)] = ""
    limit: Annotated[int, Query(ge=1, le=100)] = 50
    offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0


def matches(q: str, *columns: ColumnElement[Any]) -> ColumnElement[bool]:
    """Any column contains `q`; `%` and `_` in it are literal characters."""
    return or_(*(c.contains(q.strip(), autoescape=True) for c in columns))


async def fetch_page(
    db: AsyncSession, stmt: Select[Any], page: ListQuery
) -> tuple[list[Row[Any]], int]:
    """One page of `stmt` (already ordered) and the full count."""
    # same FROM and WHERE without the columns, so their count subqueries run for the page only
    count = stmt.with_only_columns(func.count(), maintain_column_froms=True).order_by(None)
    total = await db.scalar(count)
    rows = (await db.execute(stmt.limit(page.limit).offset(page.offset))).all()
    return list(rows), total or 0
