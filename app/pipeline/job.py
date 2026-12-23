"""The PR job (spec §8.4): organize_documents → build_index → commit_branch → open_pr.

It reads everything it needs from MySQL and disk up front into plain values (`Job`), so no ORM
object is used across slow awaits. Progress goes to `pull_requests.progress` after each step;
success and failure are written under `keys.lock_rag`."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import keys, moderation
from app.documents import storage
from app.documents.schema import DocSchema
from app.errors import ApiError
from app.http import shared_http
from app.models import Bot, Document, PullRequest, Rag
from app.pipeline import cache, claude_fill, embed, github_write
from app.pipeline.claude_fill import LlmError
from app.pipeline.embed import EmbedError
from app.pipeline.files import DocBuild, FileSet, build_file_set, env_names, user_file_paths
from app.pipeline.github_write import GitHubWriteError, RepoWriter
from app.pipeline.limits import FILLS, JOBS
from app.pipeline.service import (
    DEFAULT_LANGUAGE,
    DEFAULT_TONE,
    STEPS,
    rag_docs,
    select_changes,
)
from app.templating import DocSlots, build_index_files, prepare_index, render_bot

log = logging.getLogger(__name__)

Factory = async_sessionmaker[AsyncSession]
GENERIC_ERROR = "PR을 만드는 중 오류가 났어요. 다시 시도해 주세요"


# --- dependencies (faked in tests) ----------------------------------------------------------


@dataclass
class JobDeps:
    fill: Callable[[str, str, DocSchema, list[dict]], Awaitable[DocSlots]]
    embed: Callable[[list[str]], Awaitable[np.ndarray]]
    writer_for: Callable[[str], Awaitable[RepoWriter]]


def get_job_deps() -> JobDeps:
    client = shared_http()
    return JobDeps(
        fill=partial(claude_fill.fill, client=client),
        embed=partial(embed.embed_chunks, client=client),
        writer_for=partial(github_write.writer_for, client=client),
    )


# --- the job's inputs, as plain values ------------------------------------------------------


@dataclass
class DocIn:
    doc_id: str
    name: str
    slug: str
    filename: str
    content_hash: str
    directory: Path


@dataclass
class Job:
    pr_id: str
    pr_type: str
    rag_name: str
    mode: str
    model: str | None
    target: dict
    branch: str
    pr_number: int | None
    docs: list[DocIn]
    bots: dict[str, str]  # rendered bot files
    bot_ids: list[str]
    bot_names: list[str]
    removed_slugs: list[str]


@dataclass
class Result:
    number: int | None = None
    url: str | None = None
    mergeable: bool | None = None
    files: list[dict] = field(default_factory=list)


def _render_bots(bots: list[Bot], slugs: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for b in bots:
        doc_slugs = [slugs[d] for d in b.doc_ids]
        tone, language = b.tone or DEFAULT_TONE, b.language or DEFAULT_LANGUAGE  # F-11 defaults
        out |= render_bot(b.slug, doc_slugs, tone, language, b.system_prompt or "")
    return out


async def _load(db: AsyncSession, pr: PullRequest) -> Job:
    rag = await db.get(Rag, pr.rag_id)
    changes = await select_changes(db, rag, pr.type, pr.bot_id)
    slugs = {d.doc_id: d.slug for d in await rag_docs(db, rag.rag_id)}
    return Job(
        pr_id=pr.pr_id,
        pr_type=pr.type,
        rag_name=rag.name or "",
        mode=rag.embedding_mode,
        model=embed.EMBED_MODEL if rag.embedding_mode == "obot" else rag.embedding_model,
        target=dict(rag.target),
        branch=pr.branch,
        pr_number=pr.number,
        docs=[
            DocIn(
                d.doc_id,
                d.name,
                d.slug,
                d.filename,
                d.content_hash or "",
                storage.doc_dir(d.rag_id, d.doc_id),
            )
            for d in changes.docs
        ],
        bots=_render_bots(changes.bots, slugs),
        bot_ids=[b.bot_id for b in changes.bots],
        bot_names=[b.name for b in changes.bots],
        removed_slugs=changes.removed_slugs,
    )


# --- steps ----------------------------------------------------------------------------------


async def _still_creating(factory: Factory, pr_id: str) -> bool:
    async with factory() as db:
        pr = await db.get(PullRequest, pr_id)
        return pr is not None and pr.status == "creating"


async def _progress(factory: Factory, pr_id: str, done: int) -> None:
    step = STEPS[min(done, len(STEPS) - 1)]
    async with factory() as db:
        pr = await db.get(PullRequest, pr_id)
        pr.progress = {"step": step, "done": done, "total": len(STEPS)}
        await db.commit()


async def _fill(doc: DocIn, deps: JobDeps) -> DocSlots:
    """Cached fill, or a Claude call. Records are read inside FILLS, so at most that many
    documents' records are in memory at once during this step."""
    slots = cache.load_fill(doc.directory, doc.content_hash)
    if slots is not None:
        return slots
    async with FILLS:
        records = await asyncio.to_thread(storage.read_records, doc.directory)
        schema = await asyncio.to_thread(storage.read_schema, doc.directory)
        slots = await deps.fill(doc.name, doc.filename, schema, records)
    cache.save_fill(doc.directory, doc.content_hash, slots)
    return slots


async def _index(job: Job, doc: DocIn, slots: DocSlots, deps: JobDeps) -> DocBuild:
    records = await asyncio.to_thread(storage.read_records, doc.directory)
    recs, chunks = await asyncio.to_thread(prepare_index, records, slots)
    vectors = None
    if job.mode == "obot":
        key = cache.chunks_key(chunks)
        vectors = cache.load_vectors(doc.directory, key, job.model)
        if vectors is None:
            vectors = await deps.embed([c["text"] for c in chunks])
            cache.save_vectors(doc.directory, key, job.model, vectors)
    files = await asyncio.to_thread(
        build_index_files, doc.slug, recs, chunks, job.mode, job.model, vectors
    )
    return DocBuild(doc.doc_id, doc.slug, doc.filename, slots, files)


def _clean(text: str, limit: int = 100) -> str:
    """User-supplied names inside Markdown: one line, no code spans or links, no @mentions."""
    text = text.translate({ord(c): None for c in "`[]"}).replace("@", "@\u200b")
    return " ".join(text.split())[:limit]


def pr_title(job: Job) -> str:
    if job.pr_type == "bot":
        return f"OBot: 봇 추가 · {_clean(', '.join(job.bot_names))}"
    verb = "챗봇 추가" if job.pr_type == "create" else "변경"
    return f"OBot: {_clean(job.rag_name)} {verb}"


def pr_body(job: Job, docs: list[DocBuild], notes: list[str]) -> str:
    lines = ["OBot이 만든 PR이에요.", ""]
    if docs:
        lines += ["## 문서", *(f"- `{d.slug}` ({_clean(d.filename)})" for d in docs), ""]
    if job.bot_names:
        lines += ["## 봇", *(f"- {_clean(n)}" for n in job.bot_names), ""]
    if job.removed_slugs:
        lines += ["## 삭제한 문서", *(f"- `{s}`" for s in job.removed_slugs), ""]
    defaults = [d.slug for d in docs if d.slots.config_source == "default"]
    if defaults:
        lines += [
            "## 기본 설정을 쓴 문서",
            "자동 설정에 실패해 기본값을 썼어요. `config.json`을 확인해 주세요.",
            *(f"- `{s}`" for s in defaults),
            "",
        ]
    if notes:
        lines += ["## 직접 확인할 것", *(f"- {n}" for n in notes), ""]
    if job.pr_type != "bot":
        names = ", ".join(f"`{n}`" for n in env_names(job.mode))
        lines += [
            "## 다음 단계",
            f"1. 서비스 `.env`에 키를 넣어 주세요: {names} (답변 LLM 키는 하나만)",
            "2. 변경 사항을 검토하고 머지해 주세요",
            "3. `POST /obot/rag/{문서 slug}/chat`으로 챗봇을 호출해 보세요",
        ]
    return "\n".join(lines).rstrip() + "\n"


async def _commit_and_open(
    job: Job, builds: list[DocBuild], deps: JobDeps, factory: Factory
) -> Result | None:
    target = job.target
    writer = await deps.writer_for(target["repo"])
    ref = job.branch if await writer.branch_sha(job.branch) else target["base_branch"]
    user_files: dict[str, str | None] = {}
    if job.pr_type != "bot":
        for path in user_file_paths(target, job.mode):
            user_files[path] = await writer.read_text(path, ref)
    fs: FileSet = await asyncio.to_thread(
        partial(
            build_file_set,
            mode=job.mode,
            target=target,
            docs=builds,
            bots=job.bots,
            removed_slugs=job.removed_slugs,
            user_files=user_files,
            bot_only=job.pr_type == "bot",
        )
    )
    if not await _still_creating(factory, job.pr_id):
        return None  # merged/closed on GitHub meanwhile: don't push (or recreate the branch)
    # shortcut: a merge landing between this check and the push leaves one orphan commit on the
    # merged obot/ branch (DB stays right: _succeed sees the status); fine unless users complain
    title = pr_title(job)
    _, paths = await writer.commit_files(job.branch, target["base_branch"], fs, title)
    await _progress(factory, job.pr_id, 3)
    result = Result(files=[{"path": p, "kind": fs.kinds.get(p, "generated")} for p in paths])
    if job.pr_number is None:
        body = pr_body(job, builds, fs.notes)
        opened = await writer.open_pr(job.branch, target["base_branch"], title, body)
        result.number, result.url, result.mergeable = opened
    return result


async def _run(factory: Factory, pr_id: str, deps: JobDeps) -> None:
    async with factory() as db:
        pr = await db.get(PullRequest, pr_id)
        if pr is None or pr.status != "creating":
            return
        job = await _load(db, pr)
        await db.commit()

    builds: list[DocBuild] = []
    if job.pr_type != "bot":
        all_slots = await asyncio.gather(*(_fill(d, deps) for d in job.docs))
        await _progress(factory, pr_id, 1)
        for doc, slots in zip(job.docs, all_slots, strict=True):  # one document in memory at a time
            builds.append(await _index(job, doc, slots, deps))
        await _progress(factory, pr_id, 2)
    result = await _commit_and_open(job, builds, deps, factory)
    if result is not None:
        await _succeed(factory, job, result)


# --- outcome --------------------------------------------------------------------------------


def _union(old: list | None, new: list) -> list:
    return list(dict.fromkeys([*(old or []), *new]))


async def _succeed(factory: Factory, job: Job, result: Result) -> None:
    async with factory() as db:
        pr = await db.get(PullRequest, job.pr_id)
        rag = await db.get(Rag, pr.rag_id)
        await keys.lock_rag(db, rag)
        await db.refresh(pr)
        if pr.status != "creating":  # merged/closed on GitHub meanwhile: the webhook's state wins
            log.info(
                "PR %s left creating during its job (%s); result not recorded", pr.pr_id, pr.status
            )
            await db.commit()
            return
        if pr.number is None:
            pr.number, pr.url, pr.mergeable = result.number, result.url, result.mergeable
        files = {f["path"]: f for f in pr.files or []}
        pr.files = list((files | {f["path"]: f for f in result.files}).values())
        pr.doc_ids = _union(pr.doc_ids, [d.doc_id for d in job.docs])
        pr.bot_ids = _union(pr.bot_ids, job.bot_ids)
        pr.removed_slugs = _union(pr.removed_slugs, job.removed_slugs)
        pr.status, pr.error = "open", None
        pr.progress = {"step": STEPS[-1], "done": len(STEPS), "total": len(STEPS)}
        rag.status = "pr_open"
        if job.docs:
            q = select(Document).where(Document.doc_id.in_([d.doc_id for d in job.docs]))
            for doc in (await db.execute(q)).scalars():
                doc.shipped = True
        if job.bot_ids:
            for bot in (await db.execute(select(Bot).where(Bot.bot_id.in_(job.bot_ids)))).scalars():
                bot.status, bot.pr_number = "pr_open", pr.number
        await db.commit()


def _error_of(exc: Exception) -> tuple[str, str]:
    match exc:
        case LlmError():
            return "LLM_ERROR", str(exc)
        case EmbedError():
            return "EMBED_ERROR", str(exc)
        case GitHubWriteError():
            return "GITHUB_ERROR", str(exc)
        case ApiError():
            return exc.code, exc.message
        case ValueError():
            return (
                "VALIDATION_ERROR",
                "생성할 수 없는 내용이 있어요. 봇 프롬프트와 문서를 확인해 주세요",
            )
    return "INTERNAL_ERROR", GENERIC_ERROR


async def _fail(factory: Factory, pr_id: str, code: str, message: str) -> None:
    """A PR that reached GitHub stays `open` (the push failed); one that never did is `failed`.
    Its RAG becomes `failed` (retryable, §5.2), or `draft` if it was never merged, so the user
    can still change the target or delete it (decided 2026-12-12)."""
    async with factory() as db:
        pr = await db.get(PullRequest, pr_id)
        if pr is None:
            return
        rag = await db.get(Rag, pr.rag_id)
        await keys.lock_rag(db, rag)
        await db.refresh(pr)
        if pr.status != "creating":  # merged/closed on GitHub meanwhile: the webhook's state wins
            await db.commit()
            return
        pr.error = {"code": code, "message": message}
        if pr.number is not None:
            pr.status = "open"
        else:
            merged = await db.scalar(
                select(PullRequest.pr_id).where(
                    PullRequest.rag_id == rag.rag_id, PullRequest.status == "merged"
                )
            )
            pr.status, rag.status = "failed", "failed" if merged else "draft"
        await db.commit()
    # after the session: the log's insert needs the RAG row locked above, from another connection
    kind = "embedding" if code == "EMBED_ERROR" else "pull_request"
    target = rag.name or rag.rag_id
    await moderation.log_failure(factory, rag.user_id, kind, target, code, message, rag.rag_id)


async def run_pr_job(factory: Factory, pr_id: str, deps: JobDeps) -> None:
    """Background task entry point; never raises."""
    async with JOBS:
        try:
            await _run(factory, pr_id, deps)
        except Exception as exc:
            code, message = _error_of(exc)
            if code == "INTERNAL_ERROR":
                log.exception("PR job %s failed", pr_id)
            else:
                log.warning("PR job %s failed: %s", pr_id, code)
            try:
                await _fail(factory, pr_id, code, message)
            except Exception:
                log.exception("could not record the failure of PR job %s", pr_id)


async def sweep_interrupted(factory: Factory) -> None:
    """At startup: jobs a restart cut off must not stay `creating` (that blocks every write)."""
    async with factory() as db:
        q = select(PullRequest.pr_id).where(PullRequest.status == "creating")
        ids = list((await db.execute(q)).scalars())
    for pr_id in ids:
        await _fail(factory, pr_id, "INTERRUPTED", "서버가 재시작돼 중단됐어요. 다시 시도해 주세요")
