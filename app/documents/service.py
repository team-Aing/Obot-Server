"""Document use cases: add, parse, resume (spec F-05, F-09, §5.3). The router stays thin."""

import asyncio
import contextlib
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import UploadFile
from sqlalchemy import func, select, update
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import keys, moderation
from app.config import get_settings
from app.db import get_sessionmaker
from app.documents import storage
from app.documents.parser import ParseError, detect_format, parse_file
from app.documents.schema import analyze
from app.errors import ApiError
from app.models import Bot, Document, PullRequest, Rag, User, new_id
from app.slugs import next_free, slugify

log = logging.getLogger(__name__)

INLINE_MAX_BYTES = 1_048_576  # larger files parse in the background
MAX_FILES_PER_UPLOAD = 20  # bounds one request's body: 20 × MAX_UPLOAD_MB
FORM_OVERHEAD = 1_048_576  # multipart boundaries and the `names` fields
PROGRESS_STEP = 5
INVALID_TYPE = "JSON·JSONL·CSV만 올릴 수 있어요"
# A 50 MB file holds all its records in memory while parsing (several hundred MB): bound the
# background parses so a burst of large uploads cannot run the server (and the LLM) out of RAM.
LARGE_PARSES = asyncio.Semaphore(2)

Factory = async_sessionmaker[AsyncSession]


def get_db_factory() -> Factory:
    """Session factory for work that outlives the request (overridden in tests)."""
    return get_sessionmaker()


def too_large_message() -> str:
    return f"파일이 너무 커요 (최대 {get_settings().max_upload_mb}MB)"


def max_bytes() -> int:
    return get_settings().max_upload_mb * 1024 * 1024


def quota_bytes() -> int:
    return get_settings().max_user_upload_mb * 1024 * 1024


def quota_message() -> str:
    return f"문서 용량을 다 썼어요 (계정당 합계 최대 {get_settings().max_user_upload_mb}MB)"


async def _quota_left(db: AsyncSession, rag: Rag, exclude: str | None = None) -> int:
    """Bytes the RAG's owner may still store (all their RAGs' source files). Locks the user row
    (after the RAG row; keep that order), so one user's concurrent uploads count one by one."""
    await db.execute(select(User.user_id).where(User.user_id == rag.user_id).with_for_update())
    used = select(func.coalesce(func.sum(Document.size_bytes), 0)).join(Rag)
    used = used.where(Rag.user_id == rag.user_id)
    if exclude is not None:
        used = used.where(Document.doc_id != exclude)
    return quota_bytes() - int(await db.scalar(used))


def clean_filename(raw: str | None) -> str:
    """Display name only: drop any client-side path and fit the column."""
    name = Path((raw or "").replace("\\", "/")).name.strip()
    return (name or "file")[:255]


def source_path(doc: Document) -> Path:
    return storage.doc_dir(doc.rag_id, doc.doc_id) / f"source.{doc.format}"


# --- RAG-level rules -------------------------------------------------------------------------


async def lock_for_write(db: AsyncSession, rag: Rag) -> bool:
    """Lock the RAG, refuse while a PR is being built, and return whether the RAG has shipped
    (some PR reached GitHub: open or merged)."""
    await keys.lock_rag(db, rag)
    rows = await db.execute(select(PullRequest.status).where(PullRequest.rag_id == rag.rag_id))
    statuses = set(rows.scalars())
    if "creating" in statuses:
        raise ApiError(409, "CONFLICT", "PR을 만드는 중이에요. 끝난 뒤 다시 시도해 주세요")
    return bool({"open", "merged"} & statuses)


def mark_rag_pending(rag: Rag) -> None:
    if rag.status == "merged":
        rag.status = "changes_pending"


async def mark_doc_written(db: AsyncSession, rag: Rag, doc: Document, shipped: bool) -> None:
    """A document changed after the RAG shipped: it is pending until a PR carries it (§5.2)."""
    if not shipped:
        return
    doc.changed = True
    mark_rag_pending(rag)
    open_prs = await db.execute(
        select(PullRequest).where(PullRequest.rag_id == rag.rag_id, PullRequest.status == "open")
    )
    for pr in open_prs.scalars():
        # the open PR no longer carries this version; the merge webhook must not clear `changed`
        pr.doc_ids = [d for d in pr.doc_ids or [] if d != doc.doc_id]


async def _log_rejected(
    factory: Factory, user_id: str, rag_id: str, filename: str, error: dict
) -> None:
    """Failure log (F-20). Its insert needs the user and RAG rows from another connection: call it
    only after the session that locked them has committed or rolled back."""
    code, message = error["code"], error["message"]
    await moderation.log_failure(factory, user_id, "upload", filename, code, message, rag_id)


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
        path, fmt, rag_id = source_path(doc), doc.format, doc.rag_id
        user_id = await db.scalar(select(Rag.user_id).where(Rag.rag_id == rag_id))
    log_error = None
    try:
        large = path.stat().st_size > INLINE_MAX_BYTES
        async with LARGE_PARSES if large else contextlib.nullcontext():
            count, fields = await asyncio.to_thread(
                _parse_and_store, path, fmt, _progress_reporter(factory, doc_id)
            )
        values: dict[str, Any] = {"status": "ok", "progress": 100, "records": count}
        values |= {"fields": fields, "error": None}
    except ParseError as e:
        values = {"status": "error", "error": {"code": e.code, "message": e.message}}
        log_error = {"code": e.code, "message": e.log_message}
    except Exception:
        log.exception("parsing document %s failed", doc_id)
        log_error = {"code": "INVALID_FILE", "message": "파일을 읽지 못했어요"}
        values = {"status": "error", "error": log_error}
    async with factory() as db:
        await db.execute(update(Document).where(Document.doc_id == doc_id).values(**values))
        await db.commit()
        if await db.get(Document, doc_id) is None:  # deleted while parsing: we wrote files again
            storage.remove_doc(rag_id, doc_id)
            return
    if log_error:
        await _log_rejected(factory, user_id, rag_id, doc.filename, log_error)


async def resume_processing(factory: Factory, before: datetime) -> None:
    """Startup sweep: finish documents a restart left in `processing` (their source is on disk).
    `before` = server start, so uploads made after it keep their own background task."""
    stuck = select(Document.doc_id).where(
        Document.status == "processing", Document.updated_at < before
    )
    async with factory() as db:
        ids = list((await db.execute(stuck)).scalars())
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
    # a slug whose folder a change PR will still delete must not be handed out again
    return set(rows.scalars()) | set(rag.deleted_slugs or [])


def _new_slug(filename: str, taken: set[str]) -> str:
    base = slugify(Path(filename).stem) or f"doc-{len(taken) + 1}"
    return next_free(base, taken)


Staged = tuple[Document | None, dict | None, int]  # (new row, error result, size)


async def _stage(rag: Rag, upload: UploadFile, name: str | None) -> Staged:
    """Copy one upload to disk before any lock is taken; the row is created later."""
    filename = clean_filename(upload.filename)
    fmt = detect_format(filename)
    if fmt is None:
        return None, error_result(filename, "INVALID_FILE", INVALID_TYPE), 0
    doc = Document(
        doc_id=new_id("doc_"),
        rag_id=rag.rag_id,
        name=(name or filename)[:255],
        filename=filename,
        format=fmt,
        status="processing",
        progress=0,
        records=0,
        fields=[],
    )
    try:
        doc.content_hash, size = await storage.save_upload(upload, source_path(doc), max_bytes())
    except storage.FileTooLarge:
        storage.remove_doc(rag.rag_id, doc.doc_id)
        return None, error_result(filename, "FILE_TOO_LARGE", too_large_message()), 0
    return doc, None, size


async def _create_rows(
    db: AsyncSession, rag: Rag, docs: list[Document], sizes: list[int]
) -> set[str]:
    """Rows for the staged documents that fit the user's quota; returns the ids that did not."""
    shipped = await lock_for_write(db, rag)
    left = await _quota_left(db, rag)
    taken = await _taken_slugs(db, rag)
    over: set[str] = set()
    for doc, size in zip(docs, sizes, strict=True):
        if size > left:
            over.add(doc.doc_id)
            continue
        left -= size
        doc.size_bytes = size
        doc.slug = _new_slug(doc.filename, taken)
        taken.add(doc.slug)
        db.add(doc)
        await mark_doc_written(db, rag, doc, shipped)
    await db.commit()
    return over


def _reject_over_quota(rag: Rag, item: Staged) -> Staged:
    doc = item[0]
    storage.remove_doc(rag.rag_id, doc.doc_id)
    return None, error_result(doc.filename, "FILE_TOO_LARGE", quota_message()), 0


async def _parse_now(db: AsyncSession, factory: Factory, doc: Document) -> dict:
    filename, rag_id = doc.filename, doc.rag_id
    await parse_document(factory, doc.doc_id)
    try:
        await _reload(db, doc)
    except ApiError as e:
        if await db.get(Rag, rag_id, populate_existing=True) is None:
            raise
        # only this file is gone: the request's other files still need their result and parse
        return error_result(filename, e.code, e.message)
    return doc_result(doc)


async def add_documents(
    db: AsyncSession,
    factory: Factory,
    rag: Rag,
    uploads: list[UploadFile],
    names: list[str] | None,
) -> tuple[list[dict], list[str]]:
    """Returns the §7.3 results in upload order and the doc ids left for background parsing."""
    rag_id = rag.rag_id  # a failed lock or commit expires `rag`
    staged: list[Staged] = []
    try:
        for i, upload in enumerate(uploads):
            raw = names[i] if names and i < len(names) else ""
            name = raw.strip() or None
            staged.append(await _stage(rag, upload, name))
        kept = [(doc, size) for doc, _, size in staged if doc is not None]
        over = await _create_rows(db, rag, [d for d, _ in kept], [s for _, s in kept])
    except BaseException:
        for doc, _, _ in staged:
            if doc is not None:
                storage.remove_doc(rag_id, doc.doc_id)
        raise
    staged = [_reject_over_quota(rag, s) if s[0] and s[0].doc_id in over else s for s in staged]
    for _, err, _ in staged:
        if err is not None:
            await _log_rejected(factory, rag.user_id, rag.rag_id, err["filename"], err["error"])

    results, later = [], []
    for doc, err, size in staged:
        if doc is None:
            results.append(err)
        elif size <= INLINE_MAX_BYTES:
            results.append(await _parse_now(db, factory, doc))
        else:
            results.append(doc_result(doc))
            later.append(doc.doc_id)
    return results, later


# --- replace / delete ------------------------------------------------------------------------


async def get_rag_doc(db: AsyncSession, rag: Rag, doc_id: str) -> Document:
    doc = await db.get(Document, doc_id)
    if doc is None or doc.rag_id != rag.rag_id:
        raise ApiError(404, "NOT_FOUND", "문서를 찾을 수 없어요")
    return doc


async def _reload(db: AsyncSession, doc: Document) -> None:
    """`doc` as its parse left it."""
    try:
        await db.refresh(doc)
    except InvalidRequestError:  # deleted since the upload committed, alone or with its RAG
        raise ApiError(404, "NOT_FOUND", "문서를 찾을 수 없어요") from None


async def get_processed_doc(db: AsyncSession, rag: Rag, doc_id: str) -> Document:
    """A document whose parse is still running cannot be replaced or deleted (files in use)."""
    doc = await get_rag_doc(db, rag, doc_id)
    if doc.status == "processing":
        raise ApiError(409, "CONFLICT", "아직 처리 중인 문서예요")
    return doc


def _swap_in(staged: Path, fmt: str) -> None:
    """Replace the old source with the staged upload (after the row is committed)."""
    for old in staged.parent.glob("source.*"):
        old.unlink()
    staged.rename(staged.parent / f"source.{fmt}")


async def _rejected(
    db: AsyncSession, factory: Factory, rag: Rag, filename: str, exc: ApiError
) -> ApiError:
    """Release the request's locks, log the rejection, and return `exc` for the caller to raise."""
    user_id, rag_id = rag.user_id, rag.rag_id  # the rollback expires `rag`
    await db.rollback()
    error = {"code": exc.code, "message": exc.message}
    await _log_rejected(factory, user_id, rag_id, filename, error)
    return exc


async def replace_document(
    db: AsyncSession, factory: Factory, rag: Rag, doc_id: str, upload: UploadFile
) -> tuple[dict, bool]:
    """Returns the response body and whether parsing still has to run in the background."""
    filename = clean_filename(upload.filename)
    fmt = detect_format(filename)
    if fmt is None:
        exc = ApiError(422, "INVALID_FILE", INVALID_TYPE)
        raise await _rejected(db, factory, rag, filename, exc)
    await get_rag_doc(db, rag, doc_id)  # 404 before any disk work
    # copy before the lock (up to MAX_UPLOAD_MB of I/O); a unique name keeps concurrent PUTs apart
    staged = storage.doc_dir(rag.rag_id, doc_id) / f"incoming-{new_id('')}"
    try:
        digest, size = await storage.save_upload(upload, staged, max_bytes())
    except storage.FileTooLarge:  # save_upload already removed the partial file
        exc = ApiError(413, "FILE_TOO_LARGE", too_large_message())
        raise await _rejected(db, factory, rag, filename, exc) from None
    try:
        shipped = await lock_for_write(db, rag)
        doc = await get_processed_doc(db, rag, doc_id)
        if size > await _quota_left(db, rag, exclude=doc_id):
            exc = ApiError(413, "FILE_TOO_LARGE", quota_message())
            raise await _rejected(db, factory, rag, filename, exc)
        doc.filename, doc.format, doc.content_hash = filename, fmt, digest
        doc.size_bytes = size
        doc.status, doc.progress, doc.error = "processing", 0, None
        await mark_doc_written(db, rag, doc, shipped)
        await db.commit()
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    _swap_in(staged, fmt)
    if size > INLINE_MAX_BYTES:
        return {"doc_id": doc_id, "status": "processing", "progress": 0}, True
    await parse_document(factory, doc_id)
    await _reload(db, doc)
    body = {"doc_id": doc_id, "status": doc.status}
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
    await lock_for_write(db, rag)
    doc = await get_processed_doc(db, rag, doc_id)
    await _detach_from_bots(db, rag, doc_id)
    if doc.shipped:  # only a folder a PR actually committed needs removing from the repo
        rag.deleted_slugs = [*(rag.deleted_slugs or []), doc.slug]
        mark_rag_pending(rag)
    await db.delete(doc)
    await db.commit()
    storage.remove_doc(rag.rag_id, doc_id)
