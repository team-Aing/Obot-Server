"""F-20: which failures are logged, with what, and only while no session holds row locks."""

from datetime import timedelta

import pytest
from sqlalchemy import delete, event, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app import moderation
from app.documents import service
from app.models import Document, FailureLog, PullRequest, Rag, new_id, utcnow
from app.pipeline import job
from app.pipeline.claude_fill import LlmError
from app.pipeline.embed import EmbedError
from tests.pipeline_fixtures import PIPELINE, FakeDeps, add_doc, make_rag

pytestmark = PIPELINE

CSV = b"sku,price\nP1,100\n"
BAD_JSONL = b'{"a":1}\n{bad\n'
BAD_LINE = "2번째 줄이 올바른 JSON이 아니에요"


@pytest.fixture
def locking():
    """Sessions whose open transaction locked or wrote rows. SQLite ignores FOR UPDATE, so the
    deadlock MySQL would hit (log_failure waiting for them) is only visible this way."""
    held: set[Session] = set()

    def executed(state):
        if not state.is_select or state.statement._for_update_arg is not None:
            held.add(state.session)

    def flushed(session, _ctx):
        held.add(session)

    listeners = {
        "do_orm_execute": executed,
        "after_flush": flushed,
        "after_commit": held.discard,
        "after_rollback": held.discard,
    }
    for name, fn in listeners.items():
        event.listen(Session, name, fn)
    yield held
    for name, fn in listeners.items():
        event.remove(Session, name, fn)


@pytest.fixture
def logged(monkeypatch, sessionmaker, locking):
    """(user_id, kind, target, code, message, rag_id) of every logged failure."""
    calls = []
    held_during: list[bool] = []

    async def record(factory, user_id, kind, target, code, message, rag_id=None):
        assert factory is sessionmaker
        # collected, not asserted here: run_pr_job swallows exceptions
        calls.append((user_id, kind, target, code, message, rag_id))
        held_during.append(bool(locking))

    monkeypatch.setattr(moderation, "log_failure", record)
    yield calls
    assert not any(held_during), "log_failure called while a session held row locks"


@pytest.fixture
async def rag(db, user_client):
    return await make_rag(db, user_client.user)


@pytest.fixture
def ids(rag):
    return rag.user_id, rag.rag_id


def _post(client, rag_id, *files):
    return client.post(f"/rags/{rag_id}/documents", files=[("files", f) for f in files])


def _put(client, rag_id, doc_id, name, data):
    return client.put(f"/rags/{rag_id}/documents/{doc_id}", files={"file": (name, data)})


def _upload(ids, target, code, message):
    return ids[0], "upload", target, code, message, ids[1]


async def test_locking_fixture_sees_row_locks(db, rag, locking):
    await db.refresh(rag)
    assert not locking  # a plain read locks nothing
    await service.keys.lock_rag(db, rag)
    assert locking == {db.sync_session}
    await db.rollback()
    assert not locking
    await db.refresh(rag)
    await service._quota_left(db, rag)
    assert locking
    await db.commit()
    assert not locking


# --- uploads ---------------------------------------------------------------------------------


async def test_upload_logs_each_failed_file_once(user_client, ids, logged):
    files = [("ok.csv", CSV), ("bad.jsonl", BAD_JSONL), ("C:\\x\\a.txt", b"x"), ("b.pdf", b"x")]
    res = await _post(user_client.client, ids[1], *files)
    assert [d["status"] for d in res.json()["documents"]] == ["ok", "error", "error", "error"]
    assert logged == [
        _upload(ids, "a.txt", "INVALID_FILE", service.INVALID_TYPE),
        _upload(ids, "b.pdf", "INVALID_FILE", service.INVALID_TYPE),
        _upload(ids, "bad.jsonl", "INVALID_FILE", BAD_LINE),
    ]


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        ("a.csv", b"kim,900101-1234567,900101-1234567\n", "열 이름이 겹쳐요"),
        ("a.jsonl", b'{"900101-1234567":1,"900101-1234567":2}\n', "필드 이름이 겹쳐요"),
    ],
)
async def test_file_content_quoted_to_the_user_is_not_logged(
    user_client, ids, logged, name, data, message
):
    res = await _post(user_client.client, ids[1], (name, data))
    assert "900101-1234567" in res.json()["documents"][0]["error"]["message"]
    assert logged == [_upload(ids, name, "INVALID_FILE", message)]


async def test_upload_too_large_logged(user_client, ids, logged, monkeypatch):
    monkeypatch.setattr(service, "max_bytes", lambda: 5)
    await _post(user_client.client, ids[1], ("a.csv", CSV))
    assert logged == [_upload(ids, "a.csv", "FILE_TOO_LARGE", service.too_large_message())]


async def test_upload_over_quota_logged(user_client, ids, logged, monkeypatch):
    monkeypatch.setattr(service, "quota_bytes", lambda: len(CSV))
    await _post(user_client.client, ids[1], ("a.csv", CSV), ("b.csv", CSV))
    assert logged == [_upload(ids, "b.csv", "FILE_TOO_LARGE", service.quota_message())]


async def test_background_parse_error_logged(user_client, ids, logged, monkeypatch):
    monkeypatch.setattr(service, "INLINE_MAX_BYTES", 5)
    res = await _post(user_client.client, ids[1], ("big.jsonl", BAD_JSONL))
    assert res.json()["documents"][0]["status"] == "processing"
    assert logged == [_upload(ids, "big.jsonl", "INVALID_FILE", BAD_LINE)]


async def test_resumed_parse_error_logged_without_internal_text(db, rag, ids, factory, logged):
    doc = await add_doc(db, rag, "a", status="processing")  # its source file is missing
    await service.resume_processing(factory, utcnow() + timedelta(seconds=1))
    assert logged == [_upload(ids, doc.filename, "INVALID_FILE", "파일을 읽지 못했어요")]


async def test_document_deleted_while_parsing_not_logged(db, rag, factory, logged, monkeypatch):
    doc = await add_doc(db, rag, "a", status="processing")
    path = service.source_path(doc)
    path.write_bytes(CSV)

    async def delete_row(factory, doc_id, _progress):
        async with factory() as other:
            await other.execute(delete(Document).where(Document.doc_id == doc_id))
            await other.commit()

    def delete_then_fail(_path, _fmt, report):
        report(50)
        raise service.ParseError("bad")

    monkeypatch.setattr(service, "_set_progress", delete_row)
    monkeypatch.setattr(service, "_parse_and_store", delete_then_fail)
    await service.parse_document(factory, doc.doc_id)
    assert logged == [] and not path.parent.exists()


async def test_replace_rejections_logged(db, user_client, rag, ids, logged, monkeypatch):
    doc_id = (await add_doc(db, rag, "a")).doc_id
    c = user_client.client
    assert (await _put(c, ids[1], doc_id, "a.txt", b"x")).status_code == 422
    with monkeypatch.context() as m:
        m.setattr(service, "max_bytes", lambda: 5)
        assert (await _put(c, ids[1], doc_id, "big.csv", CSV)).status_code == 413
    with monkeypatch.context() as m:
        m.setattr(service, "quota_bytes", lambda: 5)
        res = await _put(c, ids[1], doc_id, "over.csv", CSV)
    assert res.status_code == 413
    assert res.json() == {"error": {"code": "FILE_TOO_LARGE", "message": service.quota_message()}}
    assert not list(service.storage.doc_dir(ids[1], doc_id).glob("incoming-*"))
    assert logged == [
        _upload(ids, "a.txt", "INVALID_FILE", service.INVALID_TYPE),
        _upload(ids, "big.csv", "FILE_TOO_LARGE", service.too_large_message()),
        _upload(ids, "over.csv", "FILE_TOO_LARGE", service.quota_message()),
    ]


async def test_replace_parse_error_logged(db, user_client, rag, ids, logged):
    doc_id = (await add_doc(db, rag, "a")).doc_id
    res = await _put(user_client.client, ids[1], doc_id, "new.jsonl", BAD_JSONL)
    assert res.status_code == 200 and res.json()["status"] == "error"
    assert logged == [_upload(ids, "new.jsonl", "INVALID_FILE", BAD_LINE)]


async def test_success_404_and_409_not_logged(db, user_client, rag, ids, logged):
    c = user_client.client
    res = await _post(c, ids[1], ("a.csv", CSV))
    doc_id = res.json()["documents"][0]["doc_id"]
    assert (await _put(c, ids[1], doc_id, "b.csv", CSV)).json()["status"] == "ok"
    assert (await _put(c, ids[1], "doc_nope", "b.csv", CSV)).status_code == 404
    await _creating(db, rag)
    assert (await _put(c, ids[1], doc_id, "b.csv", CSV)).status_code == 409
    assert (await _post(c, ids[1], ("a.csv", CSV))).status_code == 409
    assert logged == []


# --- PR jobs ---------------------------------------------------------------------------------


async def _creating(db, rag, **kw) -> str:
    pr = PullRequest(
        pr_id=new_id("pr_"),
        rag_id=rag.rag_id,
        type="create",
        status="creating",
        branch="obot/sangpum-annae",
        **kw,
    )
    db.add(pr)
    await db.commit()
    return pr.pr_id


@pytest.mark.parametrize(
    ("exc", "kind", "code", "message"),
    [
        (EmbedError("임베딩 서버 오류"), "embedding", "EMBED_ERROR", "임베딩 서버 오류"),
        (LlmError("Claude 오류"), "pull_request", "LLM_ERROR", "Claude 오류"),
        (RuntimeError("secret"), "pull_request", "INTERNAL_ERROR", job.GENERIC_ERROR),
    ],
)
async def test_failed_job_logged(db, sessionmaker, rag, ids, logged, exc, kind, code, message):
    await add_doc(db, rag, "products")
    pr_id = await _creating(db, rag)
    await job.run_pr_job(sessionmaker, pr_id, FakeDeps(fill_error=exc).as_job_deps())
    assert logged == [(ids[0], kind, "상품 안내", code, message, ids[1])]


async def test_failed_push_to_open_pr_logged(db, sessionmaker, rag, ids, logged):
    await add_doc(db, rag, "products")
    pr_id = await _creating(db, rag, number=7)
    fake = FakeDeps()
    fake.writer.fail_commit = True
    await job.run_pr_job(sessionmaker, pr_id, fake.as_job_deps())
    message = "GitHub에 쓰지 못했어요"
    assert logged == [(ids[0], "pull_request", "상품 안내", "GITHUB_ERROR", message, ids[1])]


async def test_interrupted_job_logged_with_rag_id_for_unnamed_rag(
    db, sessionmaker, rag, ids, logged
):
    rag.name = None
    await _creating(db, rag)
    await job.sweep_interrupted(sessionmaker)
    ((user_id, kind, target, code, _message, rag_id),) = logged
    assert (user_id, kind, target, code) == (ids[0], "pull_request", ids[1], "INTERRUPTED")
    assert rag_id == ids[1]


async def test_successful_job_not_logged(db, sessionmaker, rag, logged):
    await add_doc(db, rag, "products")
    pr_id = await _creating(db, rag)
    await job.run_pr_job(sessionmaker, pr_id, FakeDeps().as_job_deps())
    db.expire_all()
    assert (await db.get(PullRequest, pr_id)).status == "open"
    assert logged == []


async def test_discarded_result_not_logged(db, sessionmaker, rag, logged):
    await add_doc(db, rag, "products")
    pr_id = await _creating(db, rag, number=7)
    fake = FakeDeps()

    async def merge_then_fail(*_args):
        async with sessionmaker() as other:
            merged = update(PullRequest).where(PullRequest.pr_id == pr_id).values(status="merged")
            await other.execute(merged)
            await other.commit()
        raise LlmError("Claude 오류")

    fake.fill = merge_then_fail
    await job.run_pr_job(sessionmaker, pr_id, fake.as_job_deps())
    db.expire_all()
    assert (await db.get(PullRequest, pr_id)).status == "merged"
    assert logged == []


# --- the log never changes an outcome (real log_failure) -------------------------------------


@pytest.fixture(params=["session", "insert"])
async def break_log(request, monkeypatch):
    """Call it to make every later log_failure hit a DB error, in its first read or its insert."""
    if request.param == "insert":

        def fail(*_args):
            raise OperationalError("INSERT", {}, Exception("db down"))

        yield lambda: event.listen(FailureLog, "before_insert", fail)
        event.remove(FailureLog, "before_insert", fail)
        return
    engine = create_async_engine("sqlite+aiosqlite://")  # no tables: every statement fails
    log_failure = moderation.log_failure

    async def with_broken_session(_factory, *args):
        await log_failure(async_sessionmaker(engine), *args)

    yield lambda: monkeypatch.setattr(moderation, "log_failure", with_broken_session)
    await engine.dispose()


async def _failures(db) -> list[FailureLog]:
    return list((await db.execute(select(FailureLog))).scalars())


async def _same_outcome(db, user, break_log, caplog, scenario) -> None:
    """Run `scenario` on a fresh RAG with the log working, then broken."""
    outcomes = []
    for broken in (False, True):
        if broken:
            break_log()
        await db.refresh(user)  # expired by the first run
        rag = await make_rag(db, user)
        result = await scenario(rag)
        db.expire_all()
        await db.refresh(rag)
        q = select(Document).where(Document.rag_id == rag.rag_id)
        docs = [
            (d.filename, d.status, d.progress, d.records, d.error)
            for d in (await db.execute(q)).scalars()
        ]
        outcomes.append((result, rag.status, docs))
        assert len(await _failures(db)) == 1  # the working run's
        assert ("could not write the failure log" in caplog.text) == broken
        rag.name = None  # unique per user: free it for the second run
        await db.commit()
    assert outcomes[0] == outcomes[1]


@pytest.mark.parametrize("file", [("b.pdf", b"x"), ("bad.jsonl", BAD_JSONL)])
async def test_broken_log_keeps_upload_outcome(db, user_client, break_log, caplog, file):
    async def upload(rag):
        res = await _post(user_client.client, rag.rag_id, file)
        (doc,) = res.json()["documents"]
        assert (res.status_code, doc["status"]) == (200, "error")
        doc.pop("doc_id")
        return doc

    await _same_outcome(db, user_client.user, break_log, caplog, upload)


async def test_broken_log_keeps_failed_job_outcome(
    db, sessionmaker, user_client, break_log, caplog
):
    async def fail_job(rag):
        await add_doc(db, rag, "products")
        pr_id = await _creating(db, rag)
        fake = FakeDeps(fill_error=LlmError("Claude 오류"))
        await job.run_pr_job(sessionmaker, pr_id, fake.as_job_deps())
        db.expire_all()
        pr = await db.get(PullRequest, pr_id)
        assert pr.status == "failed"
        return pr.status, pr.error, pr.number, pr.progress

    await _same_outcome(db, user_client.user, break_log, caplog, fail_job)


async def test_log_for_deleted_rag_or_user(db, sessionmaker, rag, ids, caplog):
    user_id, rag_id = ids
    await db.execute(delete(Rag).where(Rag.rag_id == rag_id))
    await db.commit()
    args = "upload", "a.csv", "INVALID_FILE", "bad", rag_id
    await moderation.log_failure(sessionmaker, "u_gone", *args)
    assert await _failures(db) == []
    await moderation.log_failure(sessionmaker, user_id, *args)
    (row,) = await _failures(db)
    assert (row.user_id, row.rag_id, row.target) == (user_id, None, "a.csv")
    assert not caplog.records  # handled, not swallowed as an error
