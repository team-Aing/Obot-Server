import io

import pytest
from fastapi import UploadFile

from app.config import get_settings
from app.documents import storage
from app.documents.schema import analyze


@pytest.fixture(autouse=True)
def storage_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _upload(data: bytes) -> UploadFile:
    return UploadFile(io.BytesIO(data), filename="a.csv")


async def test_save_upload_hash_and_size(tmp_path):
    dest = storage.doc_dir("r1", "d1") / "source.csv"
    digest, size = await storage.save_upload(_upload(b"a,b\n1,2\n"), dest, 100)
    assert size == 8 and len(digest) == 64 and dest.read_bytes() == b"a,b\n1,2\n"
    assert dest.is_relative_to(tmp_path)


async def test_save_upload_over_limit_removes_partial():
    dest = storage.doc_dir("r1", "d1") / "source.csv"
    with pytest.raises(storage.FileTooLarge):
        await storage.save_upload(_upload(b"x" * 11), dest, 10)
    assert not dest.exists()


def test_write_then_read_roundtrip():
    d = storage.doc_dir("r1", "d1")
    records = [{"이름": "사과", "n": 1}]
    storage.write_parsed(d, records, analyze(records))
    assert storage.read_records(d) == records
    assert storage.read_schema(d).fields[0].name == "이름"


def test_remove_doc_missing_ok():
    storage.remove_doc("r1", "nope")
    d = storage.doc_dir("r1", "d1")
    storage.write_parsed(d, [{"a": 1}], analyze([{"a": 1}]))
    storage.remove_doc("r1", "d1")
    assert not d.exists()
