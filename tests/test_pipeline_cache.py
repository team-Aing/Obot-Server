import numpy as np
import pytest

from app.config import get_settings
from app.pipeline import cache
from app.templating import default_slots

RECORDS = [{"name": "a", "price": 1}, {"name": "b", "price": 2}]


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def test_fill_roundtrip(storage):
    slots = default_slots(RECORDS, "p.csv")
    cache.save_fill(storage, "h1", slots)
    assert cache.load_fill(storage, "h1") == slots
    assert cache.load_fill(storage, "other") is None


def test_fill_keyed_by_template_version(storage, monkeypatch):
    cache.save_fill(storage, "h1", default_slots(RECORDS, "p.csv"))
    monkeypatch.setattr(cache, "TEMPLATE_VERSION", "9.9.9")
    assert cache.load_fill(storage, "h1") is None


def test_corrupt_cache_is_a_miss(storage):
    cache.save_fill(storage, "h1", default_slots(RECORDS, "p.csv"))
    next((storage / "cache").glob("fill-*.json")).write_text("{oops")
    assert cache.load_fill(storage, "h1") is None


def test_vectors_roundtrip(storage):
    v = np.random.default_rng(0).random((3, 4), dtype=np.float32)
    cache.save_vectors(storage, "k", "obot-embed", v)
    np.testing.assert_array_equal(cache.load_vectors(storage, "k", "obot-embed"), v)
    assert cache.load_vectors(storage, "k", "other-model") is None


def test_a_deleted_document_is_not_brought_back(storage):
    with pytest.raises(FileNotFoundError):
        cache.save_vectors(storage / "gone", "k", "obot-embed", np.zeros((1, 4)))
    assert not (storage / "gone").exists()


def test_chunks_key_changes_with_text():
    a = [{"i": 0, "record_id": "1", "text": "x"}]
    b = [{"i": 0, "record_id": "1", "text": "y"}]
    assert cache.chunks_key(a) == cache.chunks_key(list(a)) != cache.chunks_key(b)
