"""FastAPI app factory."""

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.errors import ErrorRes, error_response, install_error_handlers
from app.routers import admin, rags


def create_app() -> FastAPI:
    app = FastAPI(title="OBot Server")
    install_error_handlers(app)
    app.include_router(admin.router)
    app.include_router(rags.router)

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
