"""Document use cases: add, parse, resume (spec F-05, F-09, §5.3). The router stays thin."""

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import UploadFile
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import keys
from app.config import get_settings
from app.db import get_sessionmaker
from app.documents import storage
from app.documents.parser import ParseError, detect_format, parse_file
from app.documents.schema import analyze
from app.errors import ApiError
from app.models import Bot, Document, PullRequest, Rag, new_id
from app.slugs import next_free, slugify

log = logging.getLogger(__name__)

INLINE_MAX_BYTES = 1_048_576  # larger files parse in the background
MAX_FILES_PER_UPLOAD = 20  # bounds one request's body: 20 × MAX_UPLOAD_MB
FORM_OVERHEAD = 1_048_576  # multipart boundaries and the `names` fields
PROGRESS_STEP = 5
INVALID_TYPE = "JSON·JSONL·CSV만 올릴 수 있어요"

Factory = async_sessionmaker[AsyncSession]


def get_db_factory() -> Factory:
    """Session factory for work that outlives the request (overridden in tests)."""
    return get_sessionmaker()


def too_large_message() -> str:
    return f"파일이 너무 커요 (최대 {get_settings().max_upload_mb}MB)"


def max_bytes() -> int:
    return get_settings().max_upload_mb * 1024 * 1024


def clean_filename(raw: str | None) -> str:
    """Display name only: drop any client-side path and fit the column."""
    name = Path((raw or "").replace("\\", "/")).name.strip()
    return (name or "file")[:255]


def source_path(doc: Document) -> Path:
    return storage.doc_dir(doc.rag_id, doc.doc_id) / f"source.{doc.format}"


# --- RAG-level rules -------------------------------------------------------------------------


async def _pr_statuses(db: AsyncSession, rag: Rag) -> set[str]:
    rows = await db.execute(select(PullRequest.status).where(PullRequest.rag_id == rag.rag_id))
    return set(rows.scalars())


async def ensure_no_pr_creating(db: AsyncSession, rag: Rag) -> None:
    if "creating" in await _pr_statuses(db, rag):
        raise ApiError(409, "CONFLICT", "PR을 만드는 중이에요. 끝난 뒤 다시 시도해 주세요")


async def is_shipped(db: AsyncSession, rag: Rag) -> bool:
    """Shipped = some PR of this RAG reached GitHub (open or merged)."""
    return bool({"open", "merged"} & await _pr_statuses(db, rag))


async def mark_doc_written(db: AsyncSession, rag: Rag, doc: Document) -> None:
    """A document changed after the RAG shipped: it is pending until a PR carries it (§5.2)."""
    if not await is_shipped(db, rag):
        return
    doc.changed = True
    if rag.status == "merged":
        rag.status = "changes_pending"
    open_prs = await db.execute(
        select(PullRequest).where(PullRequest.rag_id == rag.rag_id, PullRequest.status == "open")
    )
    for pr in open_prs.scalars():
        # the open PR no longer carries this version; the merge webhook must not clear `changed`
        pr.doc_ids = [d for d in pr.doc_ids or [] if d != doc.doc_id]


# --- parsing ---------------------------------------------------------------------------------


async def _set_progress(factory: Factory, doc_id: str, progress: int) -> None:
    async with factory() as db:
        await db.execute(
            update(Document)
            .where(Document.doc_id == doc_id, Document.status == "processing")
            .values(progress=progress)
        )
        await db.commit()


def _progress_reporter(factory: Factory, doc_id: str):
    """Thread-side callback that schedules throttled progress writes on the event loop."""
    loop = asyncio.get_running_loop()
    last = [0]

    def report(progress: int) -> None:
        if progress < 100 and progress - last[0] >= PROGRESS_STEP:
            last[0] = progress
            # wait for the write: keeps writes ordered and done before the final status write
            asyncio.run_coroutine_threadsafe(
                _set_progress(factory, doc_id, progress), loop
            ).result()

    return report


def _parse_and_store(path: Path, fmt: str, report) -> tuple[int, list[str]]:
    records = parse_file(path, fmt, report)
    schema = analyze(records)
    storage.write_parsed(path.parent, records, schema)
    return schema.records, [f.name for f in schema.fields]


async def parse_document(factory: Factory, doc_id: str) -> None:
    async with factory() as db:
        doc = await db.get(Document, doc_id)
        if doc is None or doc.status != "processing":
            return
        path, fmt = source_path(doc), doc.format
    try:
        count, fields = await asyncio.to_thread(
            _parse_and_store, path, fmt, _progress_reporter(factory, doc_id)
        )
        values: dict[str, Any] = {"status": "ok", "progress": 100, "records": count}
        values |= {"fields": fields, "error": None}
    except ParseError as e:
        values = {"status": "error", "error": {"code": e.code, "message": e.message}}
    except Exception:
        log.exception("parsing document %s failed", doc_id)
        values = {
            "status": "error",
            "error": {"code": "INVALID_FILE", "message": "파일을 읽지 못했어요"},
        }
    async with factory() as db:
        await db.execute(update(Document).where(Document.doc_id == doc_id).values(**values))
        await db.commit()


async def resume_processing(factory: Factory) -> None:
    """Startup sweep: finish documents a restart left in `processing` (their source is on disk)."""
    async with factory() as db:
        ids = (
            await db.execute(select(Document.doc_id).where(Document.status == "processing"))
        ).scalars()
        ids = list(ids)
    for doc_id in ids:
        await parse_document(factory, doc_id)


# --- upload ----------------------------------------------------------------------------------


def error_result(filename: str, code: str, message: str, doc_id: str | None = None) -> dict:
    return {"doc_id": doc_id, "filename": filename, "status": "error"} | {
        "error": {"code": code, "message": message}
    }


def doc_result(doc: Document) -> dict:
    if doc.status == "error":
        return error_result(doc.filename, doc.error["code"], doc.error["message"], doc.doc_id)
    out = {"doc_id": doc.doc_id, "name": doc.name, "slug": doc.slug, "filename": doc.filename}
    out |= {"format": doc.format, "status": doc.status}
    if doc.status == "processing":
        return out | {"progress": doc.progress}
    return out | {"records": doc.records, "fields": len(doc.fields or [])}


async def _taken_slugs(db: AsyncSession, rag: Rag) -> set[str]:
    rows = await db.execute(select(Document.slug).where(Document.rag_id == rag.rag_id))
    return set(rows.scalars())


def _new_slug(filename: str, taken: set[str]) -> str:
    base = slugify(Path(filename).stem) or f"doc-{len(taken) + 1}"
    return next_free(base, taken)


async def _add_one(
    db: AsyncSession, rag: Rag, upload: UploadFile, name: str | None, taken: set[str]
) -> tuple[Document | None, dict | None, int]:
    """Store one upload and create its row. Returns (doc, error result, size)."""
    filename = clean_filename(upload.filename)
    fmt = detect_format(filename)
    if fmt is None:
        return None, error_result(filename, "INVALID_FILE", INVALID_TYPE), 0
    doc = Document(
        doc_id=new_id("doc_"),
        rag_id=rag.rag_id,
        filename=filename,
        format=fmt,
        status="processing",
        progress=0,
        records=0,
        fields=[],
    )
    try:
        digest, size = await storage.save_upload(upload, source_path(doc), max_bytes())
    except storage.FileTooLarge:
        storage.remove_doc(rag.rag_id, doc.doc_id)
        return None, error_result(filename, "FILE_TOO_LARGE", too_large_message()), 0
    doc.slug = _new_slug(filename, taken)
    doc.name = (name or filename)[:255]
    doc.content_hash = digest
    taken.add(doc.slug)
    db.add(doc)
    await mark_doc_written(db, rag, doc)
    return doc, None, size


async def add_documents(
    db: AsyncSession,
    factory: Factory,
    rag: Rag,
    uploads: list[UploadFile],
    names: list[str] | None,
) -> tuple[list[dict], list[str]]:
    """Returns the §7.3 results in upload order and the doc ids left for background parsing."""
    await keys.lock_rag(db, rag)
    await ensure_no_pr_creating(db, rag)
    taken = await _taken_slugs(db, rag)
    added: list[tuple[Document | None, dict | None, int]] = []
    for i, upload in enumerate(uploads):
        name = names[i] if names and i < len(names) and names[i].strip() else None
        added.append(await _add_one(db, rag, upload, name, taken))
    await db.commit()

    later = []
    for doc, _err, size in added:
        if doc is None:
            continue
        if size <= INLINE_MAX_BYTES:
            await parse_document(factory, doc.doc_id)
            await db.refresh(doc)
        else:
            later.append(doc.doc_id)
    return [err if doc is None else doc_result(doc) for doc, err, _size in added], later


# --- replace / delete ------------------------------------------------------------------------


async def get_rag_doc(db: AsyncSession, rag: Rag, doc_id: str) -> Document:
    doc = await db.get(Document, doc_id)
    if doc is None or doc.rag_id != rag.rag_id:
        raise ApiError(404, "NOT_FOUND", "문서를 찾을 수 없어요")
    return doc


async def get_processed_doc(db: AsyncSession, rag: Rag, doc_id: str) -> Document:
    """A document whose parse is still running cannot be replaced or deleted (files in use)."""
    doc = await get_rag_doc(db, rag, doc_id)
    if doc.status == "processing":
        raise ApiError(409, "CONFLICT", "아직 처리 중인 문서예요")
    return doc


async def _store_replacement(doc: Document, upload: UploadFile, fmt: str) -> tuple[str, int]:
    """Write next to the old file first, so an oversized upload leaves the document intact."""
    directory = storage.doc_dir(doc.rag_id, doc.doc_id)
    incoming = directory / "incoming"
    try:
        digest, size = await storage.save_upload(upload, incoming, max_bytes())
    except storage.FileTooLarge:
        raise ApiError(413, "FILE_TOO_LARGE", too_large_message()) from None
    for old in directory.glob("source.*"):
        old.unlink()
    incoming.rename(directory / f"source.{fmt}")
    return digest, size


async def replace_document(
    db: AsyncSession, factory: Factory, rag: Rag, doc_id: str, upload: UploadFile
) -> tuple[dict, bool]:
    """Returns the response body and whether parsing still has to run in the background."""
    await keys.lock_rag(db, rag)
    await ensure_no_pr_creating(db, rag)
    doc = await get_processed_doc(db, rag, doc_id)
    filename = clean_filename(upload.filename)
    fmt = detect_format(filename)
    if fmt is None:
        raise ApiError(422, "INVALID_FILE", INVALID_TYPE)
    digest, size = await _store_replacement(doc, upload, fmt)
    doc.filename, doc.format, doc.content_hash = filename, fmt, digest
    doc.status, doc.progress, doc.error = "processing", 0, None
    await mark_doc_written(db, rag, doc)
    await db.commit()
    if size > INLINE_MAX_BYTES:
        return {"doc_id": doc.doc_id, "status": "processing", "progress": 0}, True
    await parse_document(factory, doc.doc_id)
    await db.refresh(doc)
    body = {"doc_id": doc.doc_id, "status": doc.status}
    return body | ({"records": doc.records} if doc.status == "ok" else {"error": doc.error}), False


async def _detach_from_bots(db: AsyncSession, rag: Rag, doc_id: str) -> None:
    """Bots lose the document (merged → modified); 409 if one would be left with none (F-09)."""
    bots = (await db.execute(select(Bot).where(Bot.rag_id == rag.rag_id))).scalars().all()
    holders = [b for b in bots if doc_id in (b.doc_ids or [])]
    orphans = [b for b in holders if len(b.doc_ids) == 1]
    if orphans:
        raise ApiError(
            409,
            "CONFLICT",
            "이 문서만 쓰는 봇이 있어요. 봇을 먼저 수정하거나 삭제해 주세요",
            bots=[{"bot_id": b.bot_id, "name": b.name} for b in orphans],
        )
    for bot in holders:
        bot.doc_ids = [d for d in bot.doc_ids if d != doc_id]
        if bot.status == "merged":
            bot.status = "modified"


async def delete_document(db: AsyncSession, rag: Rag, doc_id: str) -> None:
    await keys.lock_rag(db, rag)
    await ensure_no_pr_creating(db, rag)
    doc = await get_processed_doc(db, rag, doc_id)
    await _detach_from_bots(db, rag, doc_id)
    if await is_shipped(db, rag):
        rag.deleted_slugs = [*(rag.deleted_slugs or []), doc.slug]
        if rag.status == "merged":
            rag.status = "changes_pending"
    await db.delete(doc)
    await db.commit()
    storage.remove_doc(rag.rag_id, doc_id)
