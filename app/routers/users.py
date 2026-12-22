"""Users endpoints: profile and settings (spec §4.2, F-18; §7.3 #35–37)."""

from typing import Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import current_session, current_user, lock_user, require_csrf
from app.config import get_settings
from app.db import get_session
from app.documents import storage
from app.documents.service import lock_for_write
from app.errors import ApiError, ErrorRes
from app.models import Rag, User, UserSession, UserSettings
from app.routers.rags import BRANCH_RE

router = APIRouter(prefix="/users", tags=["users"])


class MeResponse(BaseModel):
    user_id: str
    name: str
    avatar_url: str | None
    role: str
    is_new: bool
    github_login: str | None
    github_connected: bool
    datagsm_connected: bool
    csrf_token: str


@router.get("/me", response_model=MeResponse)
async def me(
    sess: UserSession = Depends(current_session),
    user: User = Depends(current_user),
) -> MeResponse:
    return MeResponse(
        user_id=user.user_id,
        name=user.name,
        avatar_url=user.avatar_url,
        role=user.role,
        is_new=user.is_new,
        github_login=user.github_login,
        github_connected=user.github_id is not None,
        datagsm_connected=user.datagsm_id is not None,
        csrf_token=sess.csrf_token,
    )


class Settings(BaseModel):
    """The response, and the PATCH body: only the fields that were sent change."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")
    default_embedding: Literal["obot", "voyage", "openai"] = "obot"
    default_llm: Literal["claude", "openai", "obot"] = "claude"
    pr_branch: str = Field("obot/setup", pattern=BRANCH_RE, max_length=255)
    theme: Literal["system", "light", "dark"] = "system"


@router.get("/me/settings", response_model=Settings, summary="Settings, or the defaults")
async def get_my_settings(
    user: User = Depends(current_user), db: AsyncSession = Depends(get_session)
):
    return await db.get(UserSettings, user.user_id) or Settings()


@router.patch(
    "/me/settings",
    response_model=Settings,
    summary="Change some settings",
    dependencies=[Depends(require_csrf)],
)
async def patch_my_settings(
    req: Settings, user: User = Depends(current_user), db: AsyncSession = Depends(get_session)
):
    await lock_user(db, user)  # two first PATCHes must not both insert
    row = await db.get(UserSettings, user.user_id)
    if row is None:
        row = UserSettings(user_id=user.user_id, **Settings().model_dump())
        db.add(row)
    for field, value in req.model_dump(exclude_unset=True).items():
        setattr(row, field, value)
    await db.commit()
    return row


class DeleteMeReq(BaseModel):
    confirm: Literal["삭제"]


@router.delete(
    "/me",
    status_code=204,
    summary="Delete the account and everything it owns",
    responses={409: {"model": ErrorRes}},
    dependencies=[Depends(require_csrf)],
)
async def delete_me(
    _req: DeleteMeReq,
    response: Response,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> None:
    owned = select(Rag).where(Rag.user_id == user.user_id).order_by(Rag.rag_id)
    rags = (await db.execute(owned)).scalars().all()
    for rag in rags:
        await lock_for_write(db, rag)  # 409 while a PR job is building from this RAG
    await lock_user(db, user)  # from here no new RAG can appear
    if (await db.execute(owned)).scalars().all() != rags:
        raise ApiError(409, "CONFLICT", "방금 데이터가 바뀌었어요. 다시 시도해 주세요")
    await db.delete(user)  # the foreign keys cascade to RAGs, documents, bots, keys, sessions
    await db.commit()
    for rag in rags:
        storage.remove_rag(rag.rag_id)
    response.delete_cookie(
        get_settings().session_cookie, httponly=True, secure=True, samesite="lax"
    )
