"""FastAPI app factory."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import keys, moderation
from app.config import get_settings, require_database_url
from app.db import get_session, get_sessionmaker
from app.documents import service as documents_service
from app.errors import ErrorRes, error_response, install_error_handlers
from app.http import shared_http
from app.models import OAuthState, UserSession, utcnow
from app.pipeline import job as pr_job
from app.routers import admin, admin_contents, admin_failures, admin_keys, admin_users, rags
from app.routers.auth import router as auth_router
from app.routers.bots import router as bots_router
from app.routers.documents import router as documents_router
from app.routers.embed import router as embed_router
from app.routers.github import router as github_router
from app.routers.guide import router as guide_router
from app.routers.llm import router as llm_router
from app.routers.pull_requests import router as pull_requests_router
from app.routers.users import router as users_router
from app.routers.webhook import router as webhook_router

log = logging.getLogger(__name__)

_CLEANUP_INTERVAL = 3600  # 1 hour


async def _cleanup_expired(factory: async_sessionmaker[AsyncSession]) -> None:
    """Hourly sweep: delete expired sessions and OAuth states to keep the tables small."""
    while True:
        await asyncio.sleep(_CLEANUP_INTERVAL)
        try:
            async with factory() as db:
                now = utcnow()
                await db.execute(delete(UserSession).where(UserSession.expires_at < now))
                await db.execute(delete(OAuthState).where(OAuthState.expires_at < now))
                await moderation.purge_old_failure_logs(db)
                await db.commit()
        except Exception:
            log.exception("cleanup of expired sessions/states failed")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # fail at startup, not on the first request, when required secrets are missing or malformed
    require_database_url()
    keys.check_master_key()
    if not get_settings().github_webhook_secret:
        log.warning(
            "GITHUB_WEBHOOK_SECRET is not set — every GitHub webhook will be rejected (401), so "
            "PR status will not sync; set it to the GitHub App's webhook secret"
        )
    # documents a restart left half-parsed finish in the background (design: startup sweep)
    started = utcnow()
    factory = get_sessionmaker()
    try:  # PR jobs a restart cut off; MySQL being down must not stop startup (/health says 503)
        await pr_job.sweep_interrupted(factory)
    except Exception:
        log.exception("startup sweep of interrupted PR jobs failed")
    resume = asyncio.create_task(documents_service.resume_processing(factory, started))
    cleanup = asyncio.create_task(_cleanup_expired(factory))
    yield
    resume.cancel()
    cleanup.cancel()
    await shared_http().aclose()


_SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "geolocation=(), camera=(), microphone=()",
}


async def _security_headers_middleware(request: Request, call_next) -> Response:
    response = await call_next(request)
    for header, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(header, value)
    return response


def create_app() -> FastAPI:
    cfg = get_settings()
    docs_url = "/docs" if cfg.docs_enabled else None
    redoc_url = "/redoc" if cfg.docs_enabled else None
    app = FastAPI(title="OBot Server", lifespan=lifespan, docs_url=docs_url, redoc_url=redoc_url)
    app.middleware("http")(_security_headers_middleware)
    install_error_handlers(app)
    app.include_router(auth_router)
    app.include_router(users_router)
    app.include_router(github_router)
    app.include_router(admin.router)
    app.include_router(admin_users.router)
    app.include_router(admin_contents.router)
    app.include_router(admin_keys.router)
    app.include_router(admin_failures.router)
    app.include_router(rags.router)
    app.include_router(documents_router)
    app.include_router(embed_router)
    app.include_router(llm_router)
    app.include_router(bots_router)
    app.include_router(guide_router)
    app.include_router(pull_requests_router)
    app.include_router(webhook_router)

    @app.get(
        "/health",
        summary="Server health (Docker healthcheck, CD poll)",
        responses={503: {"model": ErrorRes}},
    )
    async def health(db: AsyncSession = Depends(get_session)) -> JSONResponse:
        try:
            await db.execute(text("SELECT 1"))
        except Exception:
            return error_response(503, "SERVICE_UNAVAILABLE", "데이터베이스에 연결할 수 없어요")
        return JSONResponse({"status": "ok", "db": "ok"})

    return app


app = create_app()
