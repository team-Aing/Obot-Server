"""Users: list, suspend, unsuspend (#47-49), spec F-20."""

from typing import Annotated, Literal

from fastapi import Depends, Query, Response
from pydantic import BaseModel, computed_field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import moderation
from app.auth import require_admin
from app.db import get_session
from app.errors import ErrorRes
from app.models import Bot, Rag, User
from app.routers.admin_common import (
    ListQuery,
    ReasonReq,
    admin_router,
    fetch_page,
    matches,
)
from app.schemas import UtcDatetime

router = admin_router()


class AdminUser(BaseModel):
    user_id: str
    login: str | None
    name: str
    avatar_url: str | None
    role: str
    bot_count: int
    rag_count: int
    created_at: UtcDatetime
    suspended_at: UtcDatetime | None
    suspended_reason: str | None

    @computed_field
    @property
    def github_url(self) -> str | None:
        return f"https://github.com/{self.login}" if self.login else None


class AdminUsersRes(BaseModel):
    items: list[AdminUser]
    total: int


@router.get("/users", response_model=AdminUsersRes, summary="List and search users")
async def list_users(
    status: Annotated[Literal["all", "active", "suspended"], Query()] = "all",
    page: ListQuery = Depends(),
    db: AsyncSession = Depends(get_session),
) -> AdminUsersRes:
    bot_count = select(func.count()).where(Bot.user_id == User.user_id).correlate(User)
    rag_count = select(func.count()).where(Rag.user_id == User.user_id).correlate(User)
    stmt = (
        select(
            User.user_id,
            User.github_login.label("login"),
            User.name,
            User.avatar_url,
            User.role,
            bot_count.scalar_subquery().label("bot_count"),
            rag_count.scalar_subquery().label("rag_count"),
            User.created_at,
            User.suspended_at,
            User.suspended_reason,
        )
        .where(matches(page.q, User.github_login, User.name))
        .order_by(User.created_at.desc(), User.user_id)
    )
    if status == "active":
        stmt = stmt.where(User.suspended_at.is_(None))
    elif status == "suspended":
        stmt = stmt.where(User.suspended_at.is_not(None))
    rows, total = await fetch_page(db, stmt, page)
    return AdminUsersRes(
        items=[AdminUser.model_validate(r, from_attributes=True) for r in rows], total=total
    )


@router.post(
    "/users/{user_id}/suspend",
    status_code=204,
    summary="Suspend a user",
    responses={404: {"model": ErrorRes}, 409: {"model": ErrorRes}},
)
async def suspend_user(
    user_id: str,
    body: ReasonReq,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_session),
) -> Response:
    await moderation.suspend_user(db, admin, user_id, body.reason)
    return Response(status_code=204)


@router.post(
    "/users/{user_id}/unsuspend",
    status_code=204,
    summary="Lift a suspension",
    responses={404: {"model": ErrorRes}, 409: {"model": ErrorRes}},
)
async def unsuspend_user(
    user_id: str,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_session),
) -> Response:
    await moderation.unsuspend_user(db, admin, user_id)
    return Response(status_code=204)
