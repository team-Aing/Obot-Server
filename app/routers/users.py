"""Users endpoints (spec §4.2)."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.auth import current_session, current_user
from app.models import User, UserSession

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
