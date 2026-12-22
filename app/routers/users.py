"""Users endpoints: profile and settings (spec §4.2, F-18; §7.3 #35 #36)."""

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import current_session, current_user, require_csrf
from app.db import get_session
from app.models import User, UserSession, UserSettings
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
    await db.refresh(user, with_for_update=True)  # two first PATCHes must not both insert
    row = await db.get(UserSettings, user.user_id)
    if row is None:
        row = UserSettings(user_id=user.user_id, **Settings().model_dump())
        db.add(row)
    for field, value in req.model_dump(exclude_unset=True).items():
        setattr(row, field, value)
    await db.commit()
    return row
