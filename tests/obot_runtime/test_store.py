import json
import threading
import time

import httpx
import numpy as np
import pytest

from tests.obot_runtime.obot_pkg import MODEL, build_package, import_fresh

RECORDS = [{"id": f"r{i}", "name": f"이름 {i}", "n": i} for i in range(150)]
DOCS = {"people": ("people.json", RECORDS), "pets": ("pets.json", RECORDS[:5])}
BOTS = {"helper": (["people", "pets"], "friendly", "ko", "You help.\nBe kind.")}
KEY = "k" + "ey-" + "abcdef123456"


def _vec(text_count, dim=8):
    return [[float(i + 1)] + [0.5] * (dim - 1) for i in range(text_count)]


def counting_transport(calls, status=200):
    def handler(request):
        body = json.loads(request.content)
        calls.append((request, body))
        if status != 200:
            return httpx.Response(status, json={"error": KEY})
        data = [
            {"index": i, "embedding": v}
            for i, v in reversed(list(enumerate(_vec(len(body["input"])))))
        ]
        return httpx.Response(200, json={"data": data})

    return httpx.MockTransport(handler)


def test_loads_docs_and_bots(tmp_path):
    build_package(tmp_path, DOCS, bots=BOTS)
    m = import_fresh(tmp_path)
    docs = m.loader.load_docs(tmp_path / "obot_rag")
    assert set(docs) == {"people", "pets"}
    d = docs["pets"]
    assert d.slug == "pets" and len(d.records) == 5 and d.records[0]["_id"] == "r0"
    assert list(d.by_id) == [f"r{i}" for i in range(5)] and d.by_id["r0"] is d.records[0]
    assert d.config["obot_base_url"] and d.chunking["strategy"] and "context" in d.prompt
    assert "search_examples" in d.routing and d.manifest["chunk_count"] == len(d.chunks) == 5
    bots = m.loader.load_bots(tmp_path / "obot_rag")
    b = bots["helper"]
    assert b.documents == ["people", "pets"] and b.tone == "friendly" and b.language == "ko"
    assert b.system_prompt == "You help.\nBe kind."


def test_obot_open_index_ok(tmp_path):
    build_package(tmp_path, DOCS, shard_bytes=128 + 8 * 2 * 60)
    m = import_fresh(tmp_path)
    doc = m.loader.load_docs(tmp_path / "obot_rag")["people"]
    assert len(doc.manifest["shards"]) == 3
    idx = m.store.open_index(doc)
    assert idx.ready.is_set() and idx.error is None
    assert idx.matrix.dtype == np.float16 and idx.matrix.shape == (150, 8)


def test_obot_checksum_mismatch_raises(tmp_path):
    build_package(tmp_path, DOCS)
    shard = tmp_path / "obot_rag/data/people/embeddings-000.f16.npy"
    raw = bytearray(shard.read_bytes())
    raw[-1] ^= 0xFF
    shard.write_bytes(bytes(raw))
    m = import_fresh(tmp_path)
    doc = m.loader.load_docs(tmp_path / "obot_rag")["people"]
    with pytest.raises(m.loader.IndexLoadError, match=r"embeddings-000\.f16\.npy"):
        m.store.open_index(doc)


@pytest.mark.parametrize("field", ["dim", "chunk_count"])
def test_obot_dim_or_count_mismatch_raises(tmp_path, field):
    build_package(tmp_path, DOCS)
    mp = tmp_path / "obot_rag/data/people/manifest.json"
    man = json.loads(mp.read_text())
    man[field] += 1
    mp.write_text(json.dumps(man))
    m = import_fresh(tmp_path)
    doc = m.loader.load_docs(tmp_path / "obot_rag")["people"]
    with pytest.raises(m.loader.IndexLoadError, match=r"embeddings-000|manifest\.json"):
        m.store.open_index(doc)


def _break_manifest(tmp_path, mutate):
    mp = tmp_path / "obot_rag/data/people/manifest.json"
    man = json.loads(mp.read_text())
    mutate(man)
    mp.write_text(json.dumps(man))
    m = import_fresh(tmp_path)
    return m


@pytest.mark.parametrize(
    "mutate",
    [
        lambda man: man.update(embedding_model=""),
        lambda man: man.pop("chunk_count"),
        lambda man: man.update(embedding_mode="bogus"),
        lambda man: man.update(content_hash="../x"),
        lambda man: man["shards"][0].update(file="../evil.npy"),
    ],
)
def test_bad_manifest_raises_naming_manifest(tmp_path, mutate):
    build_package(tmp_path, DOCS)
    m = _break_manifest(tmp_path, mutate)
    with pytest.raises(m.loader.IndexLoadError, match=r"manifest\.json"):
        m.loader.load_docs(tmp_path / "obot_rag")


def test_bot_slug_must_match_file_name(tmp_path):
    build_package(tmp_path, DOCS, bots=BOTS)
    bp = tmp_path / "obot_rag/bots/helper.md"
    bp.write_text(bp.read_text().replace("slug: helper", "slug: other"))
    m = import_fresh(tmp_path)
    with pytest.raises(m.loader.IndexLoadError, match="helper.md"):
        m.loader.load_bots(tmp_path / "obot_rag")


def _skip_backoff(monkeypatch, m, seconds=601):
    now = time.monotonic()
    monkeypatch.setattr(m.store, "clock", lambda: now + seconds)


def test_ensure_building_single_start_under_race(tmp_path, monkeypatch):
    _user_env(monkeypatch, tmp_path)
    build_package(tmp_path, DOCS, mode="user")
    m = import_fresh(tmp_path, counting_transport([], status=500))
    doc = m.loader.load_docs(tmp_path / "obot_rag")["people"]
    idx = m.store.open_index(doc)
    idx.thread.join(5)
    assert idx.error and not idx.ready.is_set()
    calls = []
    m.embed_client.TRANSPORT = counting_transport(calls)
    _skip_backoff(monkeypatch, m)
    barrier = threading.Barrier(8)

    def go():
        barrier.wait(5)
        m.store.ensure_building(idx, doc)

    ts = [threading.Thread(target=go, daemon=True) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    assert idx.ready.wait(5) and idx.error is None
    assert [len(b["input"]) for _, b in calls] == [64, 64, 22]
    assert not list((tmp_path / "cache/people").glob("*.tmp"))


def test_template_major_mismatch_raises(tmp_path):
    build_package(tmp_path, DOCS)
    cp = tmp_path / "obot_rag/data/people/config.json"
    cfg = json.loads(cp.read_text())
    cfg["obot_template_version"] = "2.0.0"
    cp.write_text(json.dumps(cfg))
    m = import_fresh(tmp_path)
    with pytest.raises(m.loader.IndexLoadError):
        m.loader.load_docs(tmp_path / "obot_rag")


def test_bad_file_raises(tmp_path):
    build_package(tmp_path, DOCS)
    (tmp_path / "obot_rag/data/people/routing.json").write_text("{nope")
    m = import_fresh(tmp_path)
    with pytest.raises(m.loader.IndexLoadError, match="routing.json"):
        m.loader.load_docs(tmp_path / "obot_rag")


def _user_env(monkeypatch, tmp_path):
    monkeypatch.setenv("EMBED_BASE_URL", "https://embed.test/v1")
    monkeypatch.setenv("EMBED_API_KEY", KEY)
    monkeypatch.setenv("EMBED_MODEL", "my/model:1")
    monkeypatch.setenv("OBOT_CACHE_DIR", str(tmp_path / "cache"))


def test_user_mode_builds_cache_then_reuses(tmp_path, monkeypatch):
    _user_env(monkeypatch, tmp_path)
    build_package(tmp_path, DOCS, mode="user")
    calls = []
    m = import_fresh(tmp_path, counting_transport(calls))
    doc = m.loader.load_docs(tmp_path / "obot_rag")["people"]
    idx = m.store.open_index(doc)
    assert idx.ready.wait(5) and idx.error is None
    cache = tmp_path / "cache/people" / f"{doc.manifest['content_hash']}-my_model_1.f16.npy"
    assert cache.exists() and np.load(cache).shape[0] == 150
    assert idx.matrix.shape[0] == 150 and idx.matrix.dtype == np.float16
    assert [len(b["input"]) for _, b in calls] == [64, 64, 22]
    assert "input" in calls[0][1] and calls[0][1]["model"] == "my/model:1"

    calls2 = []
    m2 = import_fresh(tmp_path, counting_transport(calls2))
    doc2 = m2.loader.load_docs(tmp_path / "obot_rag")["people"]
    idx2 = m2.store.open_index(doc2)
    assert idx2.ready.is_set() and calls2 == []


def test_user_mode_failure_then_retry(tmp_path, monkeypatch):
    _user_env(monkeypatch, tmp_path)
    build_package(tmp_path, DOCS, mode="user")
    m = import_fresh(tmp_path, counting_transport([], status=500))
    doc = m.loader.load_docs(tmp_path / "obot_rag")["pets"]
    idx = m.store.open_index(doc)
    deadline = time.time() + 5
    while idx.error is None and time.time() < deadline:
        time.sleep(0.01)
    assert idx.error and KEY not in idx.error and not idx.ready.is_set()
    m.embed_client.TRANSPORT = counting_transport([])
    _skip_backoff(monkeypatch, m)
    deadline = time.time() + 5
    while idx.error is not None and time.time() < deadline:
        m.store.ensure_building(idx, doc)
        time.sleep(0.01)
    assert idx.ready.wait(5) and idx.error is None and idx.matrix.shape[0] == 5


def test_user_cache_rowcount_mismatch_rebuilds(tmp_path, monkeypatch):
    _user_env(monkeypatch, tmp_path)
    build_package(tmp_path, DOCS, mode="user")
    m = import_fresh(tmp_path, counting_transport([]))
    doc = m.loader.load_docs(tmp_path / "obot_rag")["pets"]
    cache = tmp_path / "cache/pets" / f"{doc.manifest['content_hash']}-my_model_1.f16.npy"
    cache.parent.mkdir(parents=True)
    np.save(cache, np.zeros((2, 8), dtype=np.float16))
    idx = m.store.open_index(doc)
    assert idx.ready.wait(5) and idx.matrix.shape[0] == 5


def test_query_prefix_obot_only(tmp_path, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_KEY", KEY)
    monkeypatch.setenv("EMBED_BASE_URL", "https://embed.test/v1")
    monkeypatch.setenv("EMBED_API_KEY", KEY)
    monkeypatch.setenv("EMBED_MODEL", "mine")
    build_package(tmp_path, DOCS)
    calls = []
    m = import_fresh(tmp_path, counting_transport(calls))
    doc = m.loader.load_docs(tmp_path / "obot_rag")["pets"]
    out = m.embed_client.embed(["질문"], "obot", doc.config, doc.manifest, query=True)
    req, body = calls[0]
    assert body == {"model": MODEL, "input": [f"Instruct: {doc.config['query_task']}\nQuery:질문"]}
    assert str(req.url) == "https://obot.test/embed/v1/embeddings"
    assert req.headers["Authorization"] == f"Bearer {KEY}"
    assert out.dtype == np.float32 and abs(np.linalg.norm(out[0]) - 1) < 1e-5
    m.embed_client.embed(["질문"], "user", doc.config, doc.manifest, query=True)
    req, body = calls[1]
    assert body == {"model": "mine", "input": ["질문"]}
    assert str(req.url) == "https://embed.test/v1/embeddings"
    # used as-is like EMBED_BASE_URL (OpenAI-style base incl. /embed/v1); /embeddings appended
    monkeypatch.setenv("OBOT_EMBED_BASE_URL", "https://over.test/embed/v1")
    m.embed_client.embed(["a"], "obot", doc.config, doc.manifest)
    assert str(calls[2][0].url) == "https://over.test/embed/v1/embeddings"
    assert calls[2][1]["input"] == ["a"]


def test_missing_key_raises_without_value(tmp_path, monkeypatch):
    monkeypatch.delenv("OBOT_EMBED_KEY", raising=False)
    monkeypatch.delenv("EMBED_API_KEY", raising=False)
    build_package(tmp_path, DOCS)
    m = import_fresh(tmp_path, counting_transport([]))
    doc = m.loader.load_docs(tmp_path / "obot_rag")["pets"]
    assert not m.embed_client.embedding_key_set("obot")
    with pytest.raises(m.embed_client.EmbeddingError, match="OBOT_EMBED_KEY not set"):
        m.embed_client.embed(["x"], "obot", doc.config, doc.manifest)
    monkeypatch.setenv("OBOT_EMBED_KEY", KEY)
    assert m.embed_client.embedding_key_set("obot")


def test_http_error_hides_key(tmp_path, monkeypatch):
    monkeypatch.setenv("OBOT_EMBED_KEY", KEY)
    build_package(tmp_path, DOCS)
    m = import_fresh(tmp_path, counting_transport([], status=500))
    doc = m.loader.load_docs(tmp_path / "obot_rag")["pets"]
    with pytest.raises(m.embed_client.EmbeddingError) as e:
        m.embed_client.embed(["x"], "obot", doc.config, doc.manifest)
    assert KEY not in str(e.value)


def test_http_client_reused(tmp_path):
    build_package(tmp_path, DOCS)
    m = import_fresh(tmp_path, counting_transport([]))
    first = m.embed_client.make_client(60.0)
    assert m.embed_client.make_client(60.0) is first
    assert m.embed_client.make_client(30.0) is not first
    m.embed_client.TRANSPORT = counting_transport([])
    assert m.embed_client.make_client(60.0) is not first


def test_failed_build_backs_off_then_resumes_remaining_batches(tmp_path, monkeypatch):
    _user_env(monkeypatch, tmp_path)
    build_package(tmp_path, DOCS, mode="user")
    calls, ok = [], counting_transport([])

    def handler(request):
        calls.append(len(json.loads(request.content)["input"]))
        if len(calls) in (3, 4):  # the last batch fails twice
            return httpx.Response(500, json={"error": KEY})
        return ok.handle_request(request)

    m = import_fresh(tmp_path, httpx.MockTransport(handler))
    now = [1000.0]
    monkeypatch.setattr(m.store, "clock", lambda: now[0])
    doc = m.loader.load_docs(tmp_path / "obot_rag")["people"]
    idx = m.store.open_index(doc)
    idx.thread.join(5)
    assert calls == [64, 64, 22] and idx.error and KEY not in idx.error
    assert m.store.retry_in(idx) == 30 and len(idx.partial) == 2
    for _ in range(5):
        now[0] += 5
        m.store.ensure_building(idx, doc)
    assert calls == [64, 64, 22] and m.store.retry_in(idx) == 5

    now[0] += 5
    m.store.ensure_building(idx, doc)
    idx.thread.join(5)
    assert calls == [64, 64, 22, 22] and m.store.retry_in(idx) == 60  # doubled

    now[0] += 60
    m.store.ensure_building(idx, doc)
    assert idx.ready.wait(5) and calls == [64, 64, 22, 22, 22]
    assert idx.matrix.shape == (150, 8) and idx.partial == [] and idx.failures == 0


def test_dim_change_between_retries_restarts_from_scratch(tmp_path, monkeypatch):
    _user_env(monkeypatch, tmp_path)
    build_package(tmp_path, DOCS, mode="user")
    calls, state = [], {"dim": 8, "fail_at": 2}

    def handler(request):
        n = len(json.loads(request.content)["input"])
        calls.append(n)
        if len(calls) == state["fail_at"]:
            return httpx.Response(500, json={"error": KEY})
        data = [{"index": i, "embedding": v} for i, v in enumerate(_vec(n, state["dim"]))]
        return httpx.Response(200, json={"data": data})

    m = import_fresh(tmp_path, httpx.MockTransport(handler))
    now = [1000.0]
    monkeypatch.setattr(m.store, "clock", lambda: now[0])
    doc = m.loader.load_docs(tmp_path / "obot_rag")["people"]
    idx = m.store.open_index(doc)
    idx.thread.join(5)
    assert calls == [64, 64] and len(idx.partial) == 1

    state["dim"] = 4  # the provider's model changed between retries
    now[0] += 30
    m.store.ensure_building(idx, doc)
    idx.thread.join(5)
    assert calls == [64, 64, 64] and idx.partial == [] and "dim" in idx.error
    assert not idx.ready.is_set() and KEY not in idx.error

    now[0] += 60
    m.store.ensure_building(idx, doc)
    assert idx.ready.wait(5) and calls == [64, 64, 64, 64, 64, 22]
    assert idx.matrix.shape == (150, 4)


def test_bot_front_matter_tolerates_spacing(tmp_path):
    build_package(tmp_path, DOCS, bots=BOTS)
    bp = tmp_path / "obot_rag/bots/helper.md"
    text = (
        bp.read_text()
        .replace("slug: helper", "slug:helper ")
        .replace("tone: friendly", "tone:  friendly")
    )
    bp.write_text(text)
    m = import_fresh(tmp_path)
    b = m.loader.load_bots(tmp_path / "obot_rag")["helper"]
    assert (b.slug, b.tone, b.documents) == ("helper", "friendly", ["people", "pets"])


def _set_top_k(value):
    def edit(d):
        cfg = json.loads((d / "config.json").read_text())
        cfg["default_top_k"] = value
        (d / "config.json").write_text(json.dumps(cfg))

    return edit


def _rewrite_first_line(name, row):
    def edit(d):
        lines = (d / name).read_text(encoding="utf-8").splitlines()
        (d / name).write_text("\n".join([json.dumps(row), *lines[1:]]) + "\n", encoding="utf-8")

    return edit


@pytest.mark.parametrize(
    ("edit", "name"),
    [
        (lambda d: (d / "config.json").write_text("[1]"), "config.json"),
        (_rewrite_first_line("records.jsonl", [1, 2]), "records.jsonl"),
        (_rewrite_first_line("chunks.jsonl", {"i": 0, "record_id": "r0"}), "chunks.jsonl"),
        (_rewrite_first_line("chunks.jsonl", {"i": 0, "text": "t"}), "chunks.jsonl"),
        (_set_top_k("5"), "config.json"),
        (_set_top_k(0), "config.json"),
        (_set_top_k(21), "config.json"),
        (_set_top_k(True), "config.json"),
    ],
)
def test_malformed_data_files_raise_naming_the_file(tmp_path, edit, name):
    build_package(tmp_path, DOCS)
    edit(tmp_path / "obot_rag/data/pets")
    m = import_fresh(tmp_path)
    with pytest.raises(m.loader.IndexLoadError, match=f"pets/{name}"):
        m.loader.load_docs(tmp_path / "obot_rag")
