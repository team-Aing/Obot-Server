import asyncio
import json
import threading
import time
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.db import Base
from app.documents import service
from app.models import Bot, Document, PullRequest, Rag, new_id, utcnow
from tests.conftest import make_user, sign_in

CSV = b"sku,price\nP1,100\nP2,200\n"


@pytest.fixture(autouse=True)
def storage_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def factory(app, sessionmaker):
    app.dependency_overrides[service.get_db_factory] = lambda: sessionmaker
    return sessionmaker


@pytest.fixture
async def rag(db, user_client):
    r = Rag(rag_id=new_id("rag_"), user_id=user_client.user.user_id, embedding_mode="obot")
    db.add(r)
    await db.commit()
    return r


def _post(client, rag_id, files, names=None):
    data = {"names": names} if names else None
    return client.post(f"/rags/{rag_id}/documents", files=[("files", f) for f in files], data=data)


async def _doc(db, doc_id) -> Document:
    db.expire_all()
    return await db.get(Document, doc_id)


async def test_upload_small_ok(user_client, rag):
    res = await _post(user_client.client, rag.rag_id, [("products.csv", CSV)], ["상품 목록"])
    assert res.status_code == 200, res.text
    (d,) = res.json()["documents"]
    assert d | {"doc_id": None} == {
        "doc_id": None,
        "name": "상품 목록",
        "slug": "products",
        "filename": "products.csv",
        "format": "csv",
        "records": 2,
        "fields": 2,
        "status": "ok",
    }


async def test_upload_name_whitespace_stripped(user_client, rag):
    res = await _post(user_client.client, rag.rag_id, [("products.csv", CSV)], ["  상품 목록  "])
    assert res.status_code == 200, res.text
    assert res.json()["documents"][0]["name"] == "상품 목록"


async def test_upload_whitespace_only_name_falls_back_to_filename(user_client, rag):
    res = await _post(user_client.client, rag.rag_id, [("products.csv", CSV)], ["   "])
    assert res.status_code == 200, res.text
    assert res.json()["documents"][0]["name"] == "products.csv"


async def test_upload_mixed_partial_200(user_client, rag):
    res = await _post(user_client.client, rag.rag_id, [("a.csv", CSV), ("notes.txt", b"hi")])
    ok, bad = res.json()["documents"]
    assert res.status_code == 200 and ok["status"] == "ok"
    assert bad == {
        "doc_id": None,
        "filename": "notes.txt",
        "status": "error",
        "error": {"code": "INVALID_FILE", "message": service.INVALID_TYPE},
    }


async def test_upload_duplicate_and_korean_slugs(user_client, rag):
    files = [("products.csv", CSV), ("products.csv", CSV), ("상품목록.csv", CSV), ("!!.csv", CSV)]
    res = await _post(user_client.client, rag.rag_id, files)
    assert [d["slug"] for d in res.json()["documents"]] == [
        "products",
        "products-2",
        "sangpummongnok",
        "doc-4",
    ]


async def test_upload_too_large_is_per_file(user_client, rag, monkeypatch):
    monkeypatch.setattr(service, "max_bytes", lambda: 10)
    res = await _post(user_client.client, rag.rag_id, [("a.csv", CSV)])
    assert res.status_code == 200
    assert res.json()["documents"][0]["error"]["code"] == "FILE_TOO_LARGE"


async def test_user_quota_counts_every_rag(db, user_client, rag, monkeypatch):
    monkeypatch.setattr(service, "quota_bytes", lambda: len(CSV) * 2)
    other = Rag(rag_id=new_id("rag_"), user_id=rag.user_id, embedding_mode="obot")
    db.add(other)
    await db.commit()
    res = await _post(user_client.client, other.rag_id, [("a.csv", CSV)])
    assert "error" not in res.json()["documents"][0]
    res = await _post(user_client.client, rag.rag_id, [("b.csv", CSV), ("c.csv", CSV)])
    first, second = res.json()["documents"]
    assert "error" not in first
    assert second["error"]["code"] == "FILE_TOO_LARGE" and "계정당" in second["error"]["message"]
    docs = (await db.execute(select(Document))).scalars().all()
    assert len(docs) == 2  # the rejected upload left no row
    assert len(list(service.storage.doc_dir(rag.rag_id, "x").parent.iterdir())) == 1  # nor files


async def test_replace_counts_new_size_not_old(db, user_client, rag, monkeypatch):
    doc_id = await _upload_one(user_client, rag)
    monkeypatch.setattr(service, "quota_bytes", lambda: len(CSV) + 5)
    ok = await _put(user_client.client, rag.rag_id, doc_id, "a.csv", CSV + b"x,1\n")
    assert ok.status_code == 200
    big = await _put(user_client.client, rag.rag_id, doc_id, "a.csv", CSV * 2)
    assert big.status_code == 413 and big.json()["error"]["code"] == "FILE_TOO_LARGE"
    leftovers = list(service.storage.doc_dir(rag.rag_id, doc_id).glob("incoming-*"))
    assert leftovers == []


async def test_upload_large_runs_in_background(db, user_client, rag, monkeypatch):
    monkeypatch.setattr(service, "INLINE_MAX_BYTES", 5)
    lines = "".join(json.dumps({"i": i}) + "\n" for i in range(200)).encode()
    res = await _post(user_client.client, rag.rag_id, [("big.jsonl", lines)])
    d = res.json()["documents"][0]
    assert d["status"] == "processing" and d["progress"] == 0
    doc = await _doc(db, d["doc_id"])  # the test client runs background tasks before returning
    assert (doc.status, doc.records, doc.progress, doc.fields) == ("ok", 200, 100, ["i"])


async def test_upload_parse_error_sets_error(user_client, rag):
    res = await _post(user_client.client, rag.rag_id, [("a.jsonl", b'{"a":1}\n{bad\n')])
    d = res.json()["documents"][0]
    assert d["doc_id"] and d["status"] == "error"
    assert d["error"] == {"code": "INVALID_FILE", "message": "2번째 줄이 올바른 JSON이 아니에요"}


async def test_upload_other_users_rag_404(db, client, rag):
    await sign_in(db, client, await make_user(db, login="bob"))
    res = await _post(client, rag.rag_id, [("a.csv", CSV)])
    assert res.status_code == 404


async def test_upload_needs_csrf(user_client, rag):
    del user_client.client.headers["X-OBot-CSRF"]
    assert (await _post(user_client.client, rag.rag_id, [("a.csv", CSV)])).status_code == 403


async def _add_pr(db, rag, status, doc_ids=()):
    pr = PullRequest(
        pr_id=new_id("pr_"),
        rag_id=rag.rag_id,
        type="create",
        status=status,
        branch="obot/x",
        doc_ids=list(doc_ids),
    )
    db.add(pr)
    await db.commit()
    return pr


async def test_upload_while_pr_creating_409(db, user_client, rag):
    await _add_pr(db, rag, "creating")
    res = await _post(user_client.client, rag.rag_id, [("a.csv", CSV)])
    assert res.status_code == 409 and res.json()["error"]["code"] == "CONFLICT"


async def test_upload_after_merge_marks_changes_pending(db, user_client, rag):
    await _add_pr(db, rag, "merged")
    await db.execute(update(Rag).where(Rag.rag_id == rag.rag_id).values(status="merged"))
    await db.commit()
    d = (await _post(user_client.client, rag.rag_id, [("a.csv", CSV)])).json()["documents"][0]
    rid = rag.rag_id
    db.expire_all()
    assert (await db.get(Rag, rid)).status == "changes_pending"
    assert (await _doc(db, d["doc_id"])).changed is True


async def test_upload_before_any_pr_not_changed(db, user_client, rag):
    d = (await _post(user_client.client, rag.rag_id, [("a.csv", CSV)])).json()["documents"][0]
    assert (await _doc(db, d["doc_id"])).changed is False


async def test_resume_processing_finishes_stuck_doc(db, rag, factory, storage_dir):
    doc = Document(
        doc_id=new_id("doc_"),
        rag_id=rag.rag_id,
        name="a",
        slug="a",
        filename="a.csv",
        format="csv",
        status="processing",
    )
    db.add(doc)
    await db.commit()
    path = service.source_path(doc)
    path.parent.mkdir(parents=True)
    path.write_bytes(CSV)
    await service.resume_processing(factory, utcnow() + timedelta(seconds=1))
    assert (await _doc(db, doc.doc_id)).status == "ok"
    rows = (await db.execute(select(Document).where(Document.status == "processing"))).all()
    assert rows == []


async def _upload_one(user_client, rag, name="products.csv", data=CSV) -> str:
    res = await _post(user_client.client, rag.rag_id, [(name, data)])
    return res.json()["documents"][0]["doc_id"]


def _put(client, rag_id, doc_id, name, data):
    return client.put(f"/rags/{rag_id}/documents/{doc_id}", files={"file": (name, data)})


async def test_replace_keeps_slug_and_marks_changed(db, user_client, rag, storage_dir):
    doc_id = await _upload_one(user_client, rag)
    await _add_pr(db, rag, "open", [doc_id])
    res = await _put(user_client.client, rag.rag_id, doc_id, "new.json", b'[{"a": 1}]')
    assert res.status_code == 200 and res.json() == {"doc_id": doc_id, "status": "ok", "records": 1}
    doc = await _doc(db, doc_id)
    assert (doc.slug, doc.format, doc.changed, doc.fields) == ("products", "json", True, ["a"])
    pr = (await db.execute(select(PullRequest))).scalar_one()
    assert pr.doc_ids == []  # the open PR no longer carries this version
    assert [p.name for p in service.source_path(doc).parent.glob("source.*")] == ["source.json"]


async def test_replace_too_large_413_keeps_old(db, user_client, rag, monkeypatch):
    doc_id = await _upload_one(user_client, rag)
    monkeypatch.setattr(service, "max_bytes", lambda: 10)
    res = await _put(user_client.client, rag.rag_id, doc_id, "a.csv", CSV)
    assert res.status_code == 413 and res.json()["error"]["code"] == "FILE_TOO_LARGE"
    doc = await _doc(db, doc_id)
    assert doc.records == 2 and service.source_path(doc).read_bytes() == CSV


async def test_replace_wrong_type_422(user_client, rag):
    doc_id = await _upload_one(user_client, rag)
    res = await _put(user_client.client, rag.rag_id, doc_id, "a.txt", b"x")
    assert res.status_code == 422 and res.json()["error"]["code"] == "INVALID_FILE"


async def test_replace_unknown_doc_404(user_client, rag):
    res = await _put(user_client.client, rag.rag_id, "doc_nope", "a.csv", CSV)
    assert res.status_code == 404


async def test_delete_204_removes_files(db, user_client, rag):
    rid, doc_id = rag.rag_id, await _upload_one(user_client, rag)
    path = service.source_path(await _doc(db, doc_id))
    res = await user_client.client.delete(f"/rags/{rid}/documents/{doc_id}")
    assert res.status_code == 204
    assert await _doc(db, doc_id) is None and not path.parent.exists()


async def _add_bot(db, rag, doc_ids, status="merged"):
    bot = Bot(
        bot_id=new_id("bot_"),
        user_id=rag.user_id,
        rag_id=rag.rag_id,
        name="b",
        slug=new_id("b-").replace("_", ""),
        doc_ids=doc_ids,
        status=status,
    )
    db.add(bot)
    await db.commit()
    return bot.bot_id


async def test_delete_bot_loses_doc_becomes_modified(db, user_client, rag):
    a, b = (
        await _upload_one(user_client, rag, "a.csv"),
        await _upload_one(user_client, rag, "b.csv"),
    )
    bot_id = await _add_bot(db, rag, [a, b])
    assert (await user_client.client.delete(f"/rags/{rag.rag_id}/documents/{a}")).status_code == 204
    db.expire_all()
    bot = await db.get(Bot, bot_id)
    assert (bot.doc_ids, bot.status) == ([b], "modified")


async def test_delete_last_doc_of_bot_409_lists_bot(db, user_client, rag):
    a = await _upload_one(user_client, rag)
    bot_id = await _add_bot(db, rag, [a])
    res = await user_client.client.delete(f"/rags/{rag.rag_id}/documents/{a}")
    assert res.status_code == 409
    assert res.json()["error"]["bots"] == [{"bot_id": bot_id, "name": "b"}]
    assert await _doc(db, a) is not None


async def test_delete_shipped_records_slug(db, user_client, rag):
    a = await _upload_one(user_client, rag)
    await db.execute(update(Document).where(Document.doc_id == a).values(shipped=True))
    await _add_pr(db, rag, "merged", [a])
    await db.execute(update(Rag).where(Rag.rag_id == rag.rag_id).values(status="merged"))
    await db.commit()
    rid = rag.rag_id
    assert (await user_client.client.delete(f"/rags/{rid}/documents/{a}")).status_code == 204
    db.expire_all()
    r = await db.get(Rag, rid)
    assert (r.deleted_slugs, r.status) == (["products"], "changes_pending")


def test_routes_limit_body_size():
    from app.routers.documents import router

    limits = {(r.path, *r.methods): r.max_body_size for r in router.routes}
    mb = service.max_bytes()
    assert limits[("/rags/{rag_id}/documents", "POST")] == 20 * mb + service.FORM_OVERHEAD
    assert limits[("/rags/{rag_id}/documents/{doc_id}", "PUT")] == mb + service.FORM_OVERHEAD


async def test_too_many_files_rejected(user_client, rag):
    files = [(f"f{i}.csv", CSV) for i in range(service.MAX_FILES_PER_UPLOAD + 1)]
    assert (await _post(user_client.client, rag.rag_id, files)).status_code == 400


async def test_filename_path_is_dropped(user_client, rag):
    res = await _post(user_client.client, rag.rag_id, [("..\\..\\evil/" + "x" * 300 + ".csv", CSV)])
    d = res.json()["documents"][0]
    assert d["status"] == "error" or "/" not in d["filename"]
    assert "\\" not in d["filename"] and "/" not in d["filename"] and len(d["filename"]) <= 255


async def test_delete_or_replace_while_processing_409(db, user_client, rag):
    doc = Document(
        doc_id=new_id("doc_"),
        rag_id=rag.rag_id,
        name="a",
        slug="a",
        filename="a.csv",
        format="csv",
        status="processing",
    )
    db.add(doc)
    await db.commit()
    rid, did = rag.rag_id, doc.doc_id
    assert (await user_client.client.delete(f"/rags/{rid}/documents/{did}")).status_code == 409
    assert (await _put(user_client.client, rid, did, "a.csv", CSV)).status_code == 409


async def test_delete_unshipped_doc_after_merge_records_nothing(db, user_client, rag):
    await _add_pr(db, rag, "merged")
    await db.execute(update(Rag).where(Rag.rag_id == rag.rag_id).values(status="merged"))
    await db.commit()
    rid = rag.rag_id
    a = await _upload_one(user_client, rag)  # added after the merge, never in a PR
    assert (await user_client.client.delete(f"/rags/{rid}/documents/{a}")).status_code == 204
    db.expire_all()
    assert (await db.get(Rag, rid)).deleted_slugs is None


async def test_pending_deleted_slug_is_not_reused(db, user_client, rag):
    await db.execute(update(Rag).where(Rag.rag_id == rag.rag_id).values(deleted_slugs=["products"]))
    await db.commit()
    res = await _post(user_client.client, rag.rag_id, [("products.csv", CSV)])
    assert res.json()["documents"][0]["slug"] == "products-2"


async def test_failed_upload_leaves_no_files(db, user_client, rag, storage_dir):
    await _add_pr(db, rag, "creating")
    res = await _post(user_client.client, rag.rag_id, [("a.csv", CSV)])
    assert res.status_code == 409
    assert not any((storage_dir / rag.rag_id).glob("*/source.*"))


async def test_resume_skips_docs_newer_than_start(db, rag, factory):
    doc = Document(
        doc_id=new_id("doc_"),
        rag_id=rag.rag_id,
        name="a",
        slug="a",
        filename="a.csv",
        format="csv",
        status="processing",
    )
    db.add(doc)
    await db.commit()
    did = doc.doc_id
    await service.resume_processing(factory, utcnow() - timedelta(hours=1))
    assert (await _doc(db, did)).status == "processing"


async def test_replace_copies_upload_before_lock(user_client, rag, monkeypatch):
    doc_id = await _upload_one(user_client, rag)
    real_lock, seen = service.lock_for_write, []

    async def checking_lock(db, r):
        seen.append(list(service.storage.doc_dir(r.rag_id, doc_id).glob("incoming*")))
        return await real_lock(db, r)

    monkeypatch.setattr(service, "lock_for_write", checking_lock)
    res = await _put(user_client.client, rag.rag_id, doc_id, "new.json", b'[{"a": 1}]')
    assert res.status_code == 200, res.text
    assert seen and seen[0], "the upload must be on disk before the RAG lock is taken"


async def test_replace_failure_after_staging_removes_incoming(user_client, rag, monkeypatch):
    doc_id = await _upload_one(user_client, rag)

    async def busy(db, r):
        raise service.ApiError(409, "CONFLICT", "busy")

    monkeypatch.setattr(service, "lock_for_write", busy)
    res = await _put(user_client.client, rag.rag_id, doc_id, "new.json", b'[{"a": 1}]')
    assert res.status_code == 409
    assert not list(service.storage.doc_dir(rag.rag_id, doc_id).glob("incoming*"))


@pytest.fixture
async def own_conn_factory(tmp_path):
    """One connection per session, as in production. The shared in-memory connection lets one
    parallel parse's rollback undo another's uncommitted status write."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/t.db", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_large_parses_run_at_most_two_at_a_time(own_conn_factory, storage_dir, monkeypatch):
    factory = own_conn_factory
    running, peak = 0, 0
    lock = threading.Lock()

    def slow_parse(path, fmt, report):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with lock:
            running -= 1
        return 1, ["name"]

    monkeypatch.setattr(service, "_parse_and_store", slow_parse)
    monkeypatch.setattr(service, "LARGE_PARSES", asyncio.Semaphore(2))  # this loop's own
    ids = []
    for i in range(4):
        doc = Document(
            doc_id=new_id("doc_"),
            rag_id="rag_x",
            name=f"d{i}",
            slug=f"d{i}",
            filename=f"d{i}.csv",
            format="csv",
            status="processing",
        )
        async with factory() as db:
            db.add(doc)
            await db.commit()
        path = service.source_path(doc)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x" * (service.INLINE_MAX_BYTES + 1))
        ids.append(doc.doc_id)
    await asyncio.gather(*(service.parse_document(factory, d) for d in ids))
    assert peak == 2
    async with factory() as db:
        assert [(await _doc(db, d)).status for d in ids] == ["ok"] * 4
