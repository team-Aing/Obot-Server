"""Pull-request endpoints (spec F-07; §7.3): start a PR job, read its status."""

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import current_user, get_owned_rag, require_csrf
from app.db import get_session
from app.documents.service import Factory, get_db_factory
from app.errors import ApiError, ErrorRes
from app.github_port import GitHubPort, get_github
from app.models import PullRequest, Rag, User
from app.pipeline import job
from app.pipeline.service import PrCreateReq, enqueue_pr
from app.routers.rags import SlugRename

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


class PrCreateRes(BaseModel):
    pr_id: str
    status: str
    branch: str
    slug_renames: list[SlugRename]


@router.post(
    "/rags/{rag_id}/pull-requests",
    status_code=202,
    response_model=PrCreateRes,
    response_model_by_alias=True,
    summary="Start a PR job (create / update / bot)",
    responses={
        400: {"model": ErrorRes},
        403: {"model": ErrorRes},
        409: {"model": ErrorRes},
        502: {"model": ErrorRes},
        503: {"model": ErrorRes},
    },
)
async def create_pull_request(
    rag_id: str,
    req: PrCreateReq,
    background: BackgroundTasks,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    gh: GitHubPort = Depends(get_github),
    factory: Factory = Depends(get_db_factory),
    deps: job.JobDeps = Depends(job.get_job_deps),
) -> PrCreateRes:
    rag = await get_owned_rag(db, rag_id, user)
    queued = await enqueue_pr(db, rag, user, req, gh)
    background.add_task(job.run_pr_job, factory, queued.pr_id, deps)
    return PrCreateRes(
        pr_id=queued.pr_id,
        status="creating",
        branch=queued.branch,
        slug_renames=[
            SlugRename(doc_id=r["doc_id"], from_=r["from"], to=r["to"]) for r in queued.slug_renames
        ],
    )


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
