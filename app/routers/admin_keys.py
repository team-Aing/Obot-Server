"""OBot keys: list, force revoke (#53, #54), spec F-20."""

from typing import Literal

from fastapi import Depends, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import moderation
from app.auth import require_admin
from app.db import get_session
from app.errors import ErrorRes
from app.models import ApiKey, Rag, User
from app.routers.admin import user_label
from app.routers.admin_common import (
    ListQuery,
    ReasonReq,
    admin_router,
    fetch_page,
    matches,
)
from app.schemas import UtcDatetime

router = admin_router()


class KeyItem(BaseModel):
    key_id: str
    prefix: str
    kind: str
    user: str
    rag_name: str | None
    created_at: UtcDatetime
    last_used_at: UtcDatetime | None
    revoked_at: UtcDatetime | None


class KeysRes(BaseModel):
    items: list[KeyItem]
    total: int


@router.get("/keys", response_model=KeysRes, summary="Every OBot key, prefix only")
async def list_keys(
    kind: Literal["all", "embed", "llm"] = "all",
    page: ListQuery = Depends(),
    db: AsyncSession = Depends(get_session),
) -> KeysRes:
    # named columns, not the entity: key_hash and key_encrypted are never loaded
    stmt = (
        select(
            ApiKey.key_id,
            ApiKey.prefix,
            ApiKey.kind,
            user_label().label("user"),
            Rag.name.label("rag_name"),
            ApiKey.created_at,
            ApiKey.last_used_at,
            ApiKey.revoked_at,
        )
        .join(Rag, Rag.rag_id == ApiKey.rag_id)
        .join(User, User.user_id == Rag.user_id)
        .where(matches(page.q, ApiKey.prefix, User.github_login, User.name, Rag.name))
        .order_by(ApiKey.created_at.desc(), ApiKey.key_id)
    )
    if kind != "all":
        stmt = stmt.where(ApiKey.kind == kind)
    rows, total = await fetch_page(db, stmt, page)
    return KeysRes(items=[KeyItem(**row._mapping) for row in rows], total=total)


@router.post(
    "/keys/{key_id}/revoke",
    status_code=204,
    summary="Force revoke a key",
    responses={404: {"model": ErrorRes}, 409: {"model": ErrorRes}},
)
async def revoke_key(
    key_id: str,
    body: ReasonReq,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_session),
) -> Response:
    await moderation.revoke_key(db, admin, key_id, body.reason)
    return Response(status_code=204)
