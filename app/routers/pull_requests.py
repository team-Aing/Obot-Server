"""Pull-request status endpoint (spec F-07; §7.3 #16)."""

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import current_user, require_csrf
from app.db import get_session
from app.errors import ApiError, ErrorRes
from app.models import PullRequest, Rag, User

router = APIRouter(
    tags=["pull_requests"],
    dependencies=[Depends(require_csrf)],
    responses={401: {"model": ErrorRes}, 404: {"model": ErrorRes}},
)


class PrDetailRes(BaseModel):
    pr_id: str
    status: str
    number: int | None
    url: str | None
    branch: str
    progress: dict[str, Any] | None
    files: list[Any]
    mergeable: bool | None
    error: dict[str, Any] | None


@router.get("/pull-requests/{pr_id}", response_model=PrDetailRes)
async def get_pull_request(
    pr_id: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> PrDetailRes:
    pr = await db.get(PullRequest, pr_id)
    if pr is None:
        raise ApiError(404, "NOT_FOUND", "PR을 찾을 수 없어요")
    rag = await db.get(Rag, pr.rag_id)
    if rag is None or rag.user_id != user.user_id:
        raise ApiError(404, "NOT_FOUND", "PR을 찾을 수 없어요")
    return PrDetailRes(
        pr_id=pr.pr_id,
        status=pr.status,
        number=pr.number,
        url=pr.url,
        branch=pr.branch,
        progress=pr.progress,
        files=pr.files or [],
        mergeable=pr.mergeable,
        error=pr.error,
    )
