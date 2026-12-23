"""Failure log (#55), spec F-20."""

from typing import Literal

from fastapi import Depends
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import FailureLog, User
from app.routers.admin import _user_label
from app.routers.admin_common import ListQuery, admin_router, fetch_page, list_query, matches
from app.schemas import UtcDatetime

router = admin_router()


class FailureItem(BaseModel):
    failure_id: str
    kind: str
    user: str
    target: str
    code: str
    message: str
    created_at: UtcDatetime


class FailuresRes(BaseModel):
    items: list[FailureItem]
    total: int


@router.get("/failures", response_model=FailuresRes, summary="Failed uploads and PR jobs")
async def list_failures(
    kind: Literal["all", "upload", "embedding", "pull_request"] = "all",
    page: ListQuery = Depends(list_query),
    db: AsyncSession = Depends(get_session),
) -> FailuresRes:
    searched = (User.github_login, User.name, FailureLog.target, FailureLog.code)
    stmt = (
        select(
            FailureLog.failure_id,
            FailureLog.kind,
            _user_label().label("user"),
            FailureLog.target,
            FailureLog.code,
            FailureLog.message,
            FailureLog.created_at,
        )
        .join(User, User.user_id == FailureLog.user_id)
        .where(matches(page.q, *searched, FailureLog.message))
        .order_by(FailureLog.created_at.desc(), FailureLog.failure_id)
    )
    if kind != "all":
        stmt = stmt.where(FailureLog.kind == kind)
    rows, total = await fetch_page(db, stmt, page)
    return FailuresRes(items=[FailureItem(**row._mapping) for row in rows], total=total)
