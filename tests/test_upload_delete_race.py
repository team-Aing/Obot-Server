"""An upload or replace whose RAG is deleted meanwhile: 404, and nothing stays on disk."""

import asyncio
import os
import secrets

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db import get_session, make_engine
from app.documents import service, storage
from app.main import create_app
from app.models import Document, Rag
from tests.conftest import make_user, sign_in
from tests.pipeline_fixtures import PIPELINE, add_doc, make_rag

pytestmark = PIPELINE

CSV = b"sku,price\nP1,100\n"
MYSQL_URL = os.environ.get("OBOT_TEST_MYSQL_URL", "")


def _post(client, rag_id):
    files = [("files", ("a.csv", CSV)), ("files", ("b.csv", CSV))]
    return client.post(f"/rags/{rag_id}/documents", files=files)


def _put(client, rag_id, doc_id):
    return client.put(f"/rags/{rag_id}/documents/{doc_id}", files={"file": ("a.csv", CSV)})


def _files(root):
    return [p for p in root.rglob("*") if p.is_file()]


def _assert_rag_gone(res, storage_root):
    assert res.status_code == 404
    assert res.json() == {"error": {"code": "NOT_FOUND", "message": "RAG를 찾을 수 없어요"}}
    assert _files(storage_root) == []


async def _delete_rows(db, rag_id):
    await db.execute(delete(Document).where(Document.rag_id == rag_id))
    await db.execute(delete(Rag).where(Rag.rag_id == rag_id))


@pytest.fixture
def delete_before_copy(sessionmaker, monkeypatch):
    """The whole RAG delete, files included, runs just before an upload is copied to disk."""
    save = storage.save_upload

    async def delete_then_save(upload, dest, max_bytes):
        rag_id = dest.parent.parent.name
        async with sessionmaker() as other:
            await _delete_rows(other, rag_id)
            await other.commit()
        storage.remove_rag(rag_id)
        return await save(upload, dest, max_bytes)

    monkeypatch.setattr(storage, "save_upload", delete_then_save)


async def test_upload_racing_rag_delete(db, user_client, pipeline_env, delete_before_copy):
    rag_id = (await make_rag(db, user_client.user)).rag_id
    _assert_rag_gone(await _post(user_client.client, rag_id), pipeline_env)


async def test_too_large_upload_racing_rag_delete(
    db, user_client, pipeline_env, delete_before_copy, monkeypatch
):
    monkeypatch.setattr(service, "max_bytes", lambda: 5)
    rag_id = (await make_rag(db, user_client.user)).rag_id
    _assert_rag_gone(await _post(user_client.client, rag_id), pipeline_env)


async def test_replace_racing_rag_delete(db, user_client, pipeline_env, delete_before_copy):
    rag = await make_rag(db, user_client.user)
    doc_id = (await add_doc(db, rag, "a")).doc_id
    _assert_rag_gone(await _put(user_client.client, rag.rag_id, doc_id), pipeline_env)


async def test_too_large_replace_racing_rag_delete(
    db, user_client, pipeline_env, delete_before_copy, monkeypatch
):
    monkeypatch.setattr(service, "max_bytes", lambda: 5)
    rag = await make_rag(db, user_client.user)
    doc_id = (await add_doc(db, rag, "a")).doc_id
    res = await _put(user_client.client, rag.rag_id, doc_id)
    assert res.status_code == 413
    assert _files(pipeline_env) == []


async def test_parse_finishing_after_rag_delete(db, user_client, factory, pipeline_env):
    rag = await make_rag(db, user_client.user)
    doc = await add_doc(db, rag, "a", status="processing")
    service.source_path(doc).write_bytes(CSV)
    parse = service._parse_and_store
    loop = asyncio.get_running_loop()

    async def delete_rag():
        async with factory() as other:
            await _delete_rows(other, rag.rag_id)
            await other.commit()
        storage.remove_rag(rag.rag_id)
        service.source_path(doc).parent.mkdir(parents=True)
        service.source_path(doc).write_bytes(CSV)

    def delete_then_parse(*args):
        asyncio.run_coroutine_threadsafe(delete_rag(), loop).result()
        return parse(*args)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(service, "_parse_and_store", delete_then_parse)
        await service.parse_document(factory, doc.doc_id)
    assert _files(pipeline_env) == []


@pytest.mark.parametrize("replace", [False, True])
async def test_rag_deleted_right_after_the_upload_commits(
    db, user_client, sessionmaker, pipeline_env, monkeypatch, replace
):
    rag = await make_rag(db, user_client.user)
    rag_id = rag.rag_id
    doc_id = (await add_doc(db, rag, "a")).doc_id if replace else None
    parse = service.parse_document

    async def delete_then_parse(factory, doc_id):
        async with sessionmaker() as other:
            await _delete_rows(other, rag_id)
            await other.commit()
        storage.remove_rag(rag_id)
        await parse(factory, doc_id)

    monkeypatch.setattr(service, "parse_document", delete_then_parse)
    c = user_client.client
    res = await (_put(c, rag_id, doc_id) if replace else _post(c, rag_id))
    assert (res.status_code, res.json()["error"]["code"]) == (404, "NOT_FOUND")
    assert _files(pipeline_env) == []


async def test_other_files_go_on_when_one_document_is_deleted(
    db, user_client, sessionmaker, pipeline_env, monkeypatch
):
    rag_id = (await make_rag(db, user_client.user)).rag_id
    parse = service.parse_document
    monkeypatch.setattr(service, "INLINE_MAX_BYTES", len(CSV))

    async def parse_then_delete(factory, doc_id):
        await parse(factory, doc_id)
        async with sessionmaker() as other:
            name = await other.scalar(select(Document.filename).where(Document.doc_id == doc_id))
            if name == "a.csv":
                await other.execute(delete(Document).where(Document.doc_id == doc_id))
                await other.commit()

    monkeypatch.setattr(service, "parse_document", parse_then_delete)
    files = [("files", (n, d)) for n, d in (("a.csv", CSV), ("b.csv", CSV), ("big.csv", CSV * 2))]
    res = await user_client.client.post(f"/rags/{rag_id}/documents", files=files)
    assert res.status_code == 200
    docs = res.json()["documents"]
    assert [d["status"] for d in docs] == ["error", "ok", "processing"]
    assert docs[0]["error"]["code"] == "NOT_FOUND"
    async with sessionmaker() as fresh:
        rows = await fresh.execute(select(Document.filename, Document.status))
        assert set(map(tuple, rows)) == {("b.csv", "ok"), ("big.csv", "ok")}


@pytest.mark.skipif(not MYSQL_URL, reason="needs OBOT_TEST_MYSQL_URL (CI MySQL)")
@pytest.mark.parametrize("replace", [False, True])
async def test_waiting_for_the_deleters_lock_on_mysql(pipeline_env, monkeypatch, replace):
    engine = make_engine(MYSQL_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    app = create_app()

    async def session():
        async with maker() as s:
            yield s

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[service.get_db_factory] = lambda: maker
    locking = asyncio.Event()
    lock_rag = service.keys.lock_rag

    async def signal_then_lock(db, rag):
        locking.set()
        await lock_rag(db, rag)

    monkeypatch.setattr(service.keys, "lock_rag", signal_then_lock)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c, maker() as db:
        user = await make_user(db, login=f"race-{secrets.token_hex(4)}")
        user.github_id = secrets.randbelow(10**12)  # re-runnable on the same database
        await sign_in(db, c, user)
        rag = await make_rag(db, user)
        rag_id = rag.rag_id
        doc_id = (await add_doc(db, rag, "a")).doc_id if replace else None
        storage.remove_rag(rag_id)
        await db.refresh(rag, with_for_update=True)
        await db.delete(rag)
        await db.flush()

        request = asyncio.create_task(_put(c, rag_id, doc_id) if replace else _post(c, rag_id))
        await asyncio.wait_for(locking.wait(), 10)
        await asyncio.sleep(0.3)
        assert not request.done()  # blocked on the row lock
        await db.commit()
        _assert_rag_gone(await request, pipeline_env)
    await engine.dispose()
