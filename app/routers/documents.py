"""Document endpoints (spec F-05, F-09; §7.3 #10, #19, #21)."""

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Response, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import current_user, get_owned_rag, require_csrf
from app.db import get_session
from app.documents import service
from app.errors import ErrorRes
from app.models import User

_MAX_FILE_BYTES = (
    service.max_bytes()
)  # read at import: route body limits are fixed when routes are built

router = APIRouter(
    tags=["documents"],
    dependencies=[Depends(require_csrf)],
    responses={401: {"model": ErrorRes}, 404: {"model": ErrorRes}, 409: {"model": ErrorRes}},
)


@router.post(
    "/rags/{rag_id}/documents",
    summary="Upload documents (one file = one document)",
    # stop oversized requests while streaming, before Starlette spools them to disk (F-05)
    max_body_size=service.MAX_FILES_PER_UPLOAD * _MAX_FILE_BYTES + service.FORM_OVERHEAD,
    form_limits={"max_files": service.MAX_FILES_PER_UPLOAD},
)
async def upload_documents(
    rag_id: str,
    background: BackgroundTasks,
    files: list[UploadFile] = File(...),
    names: list[str] | None = Form(None),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    factory: service.Factory = Depends(service.get_db_factory),
) -> dict:
    rag = await get_owned_rag(db, rag_id, user)
    results, later = await service.add_documents(db, factory, rag, files, names)
    for doc_id in later:
        background.add_task(service.parse_document, factory, doc_id)
    return {"documents": results}


@router.put(
    "/rags/{rag_id}/documents/{doc_id}",
    summary="Replace a document's file",
    max_body_size=_MAX_FILE_BYTES + service.FORM_OVERHEAD,
    form_limits={"max_files": 1},
)
async def replace_document(
    rag_id: str,
    doc_id: str,
    background: BackgroundTasks,
    file: UploadFile = File(...),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
    factory: service.Factory = Depends(service.get_db_factory),
) -> dict:
    rag = await get_owned_rag(db, rag_id, user)
    body, later = await service.replace_document(db, factory, rag, doc_id, file)
    if later:
        background.add_task(service.parse_document, factory, doc_id)
    return body


@router.delete("/rags/{rag_id}/documents/{doc_id}", status_code=204, summary="Delete a document")
async def delete_document(
    rag_id: str,
    doc_id: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_session),
) -> Response:
    rag = await get_owned_rag(db, rag_id, user)
    await service.delete_document(db, rag, doc_id)
    return Response(status_code=204)
