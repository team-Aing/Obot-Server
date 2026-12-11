import hashlib
import io
import json

import numpy as np
import pytest

from app.templating import (
    KEY_LIKE,
    TEMPLATE_VERSION,
    TEMPLATES_DIR,
    assign_ids,
    build_index_files,
    chunk_records,
    default_slots,
    fixed_files,
    prepare_index,
    render_bot,
    render_document,
)

RECORDS = [
    {"id": "a", "name": "하나", "n": 1},
    {"id": "b", "name": "둘", "n": 2},
    {"id": "c", "name": "셋", "n": 3},
]
NASTY = 'q"uote\nnew}}line {{x}} 한글'


def _slots():
    return default_slots(RECORDS, "f.json")


def test_fixed_files_verbatim():
    files = fixed_files()
    assert "obot_rag/__init__.py" in files and "obot_rag/chunker.py" in files
    assert not any(k.endswith(".pyc") or "__pycache__" in k for k in files)
    for k, v in files.items():
        assert (
            v == (TEMPLATES_DIR / "obot_rag" / "fixed" / k.removeprefix("obot_rag/")).read_bytes()
        )


def test_render_document_json_safe():
    s = _slots()
    s.config.doc_summary = NASTY
    s.config.query_task = NASTY
    s.chunking.record_template = NASTY
    s.routing.search_examples = [NASTY, '"', "\\"]
    out = render_document("doc", NASTY, s, "https://o.example/x")
    b = "obot_rag/data/doc/"
    cfg = json.loads(out[b + "config.json"])
    assert cfg["doc_summary"] == NASTY and cfg["document"] == NASTY
    assert cfg["obot_template_version"] == TEMPLATE_VERSION
    assert cfg["slug"] == "doc" and cfg["config_source"] == "default"
    assert cfg["obot_base_url"] == "https://o.example/x"
    assert json.loads(out[b + "chunking.json"])["record_template"] == NASTY
    assert json.loads(out[b + "routing.json"])["search_examples"] == [NASTY, '"', "\\"]


def test_prompt_md_contains_rules_and_slots():
    s = _slots()
    s.prompt.answer_rules = ["rule one", "규칙 둘"]
    s.prompt.service_context = "ctx!"
    s.prompt.aggregate_hint = "hint!"
    text = render_document("doc", "f", s, "u")["obot_rag/data/doc/prompt.md"]
    for needle in (
        "rule one",
        "규칙 둘",
        "ctx!",
        "hint!",
        "Answer only from the provided context",
        "don't know",
        "language of the question",
        "record ids",
    ):
        assert needle in text
    assert "{{" not in text and "{%" not in text


def _build(slug, records, slots, *args, **kwargs):
    recs, chunks = prepare_index(records, slots)
    return build_index_files(slug, recs, chunks, *args, **kwargs)


def test_build_index_files_writes_the_given_chunks():
    recs, chunks = prepare_index(RECORDS, _slots())
    assert [r["_id"] for r in recs] == ["a", "b", "c"] and len(chunks) == 3
    f = build_index_files("doc", recs, chunks[:2], "obot", "m", _vecs(2))
    m = json.loads(f["obot_rag/data/doc/manifest.json"])
    assert m["chunk_count"] == 2 and len(f["obot_rag/data/doc/chunks.jsonl"].splitlines()) == 2
    with pytest.raises(ValueError, match="shape"):
        build_index_files("doc", recs, chunks, "obot", "m", _vecs(2))


def _vecs(n, dim=4):
    return np.random.default_rng(0).normal(size=(n, dim)) * 5


def test_index_obot_mode():
    s = _slots()
    f = _build("doc", RECORDS, s, "obot", "obot-embed-v1", _vecs(3))
    b = "obot_rag/data/doc/"
    m = json.loads(f[b + "manifest.json"])
    arr = np.load(io.BytesIO(f[b + m["shards"][0]["file"]]), allow_pickle=False)
    assert arr.dtype == np.float16 and arr.shape == (3, 4)
    assert np.allclose(np.linalg.norm(arr.astype(np.float32), axis=1), 1, atol=1e-2)
    assert m["shards"][0]["sha256"] == hashlib.sha256(f[b + m["shards"][0]["file"]]).hexdigest()
    assert m["content_hash"] == hashlib.sha256(f[b + "chunks.jsonl"]).hexdigest()
    assert (m["embedding_mode"], m["embedding_model"], m["dim"], m["normalized"]) == (
        "obot",
        "obot-embed-v1",
        4,
        True,
    )
    assert m["chunk_count"] == 3 and m["obot_template_version"] == TEMPLATE_VERSION
    assert f[b + "records.jsonl"].decode().splitlines()[0].count('"_id": "a"') == 1


def test_index_shards_split():
    limit = 128 + 8 * 2  # 2 rows (8 bytes each) per shard
    recs = [{"id": str(i), "name": "x"} for i in range(5)]
    s = default_slots(recs, "f")
    f = _build("doc", recs, s, "obot", "m", _vecs(5), shard_bytes=limit)
    m = json.loads(f["obot_rag/data/doc/manifest.json"])
    assert len(m["shards"]) == 3 and sum(x["rows"] for x in m["shards"]) == m["chunk_count"] == 5
    for x in m["shards"]:
        assert len(f["obot_rag/data/doc/" + x["file"]]) <= limit
    assert [x["file"] for x in m["shards"]][0] == "embeddings-000.f16.npy"


def test_index_user_mode():
    f = _build("doc", RECORDS, _slots(), "user", None, None)
    assert not any(k.endswith(".npy") for k in f)
    m = json.loads(f["obot_rag/data/doc/manifest.json"])
    assert m["shards"] == [] and m["dim"] is None and m["embedding_model"] is None


def test_index_vectors_rejected_in_user_mode_and_required_in_obot():
    with pytest.raises(ValueError):
        _build("d", RECORDS, _slots(), "user", None, _vecs(3))
    with pytest.raises(ValueError):
        _build("d", RECORDS, _slots(), "obot", "m", None)


def test_chunks_jsonl_equals_chunk_records():
    s = _slots()
    f = _build("doc", RECORDS, s, "user", None, None)
    lines = f["obot_rag/data/doc/chunks.jsonl"].decode().splitlines()
    expected = chunk_records(assign_ids(RECORDS, s.config.id_field), s)
    assert [json.loads(x) for x in lines] == expected


def test_index_rejects_missing_model_and_non_finite_vectors():
    with pytest.raises(ValueError):
        _build("d", RECORDS, _slots(), "obot", "", _vecs(3))
    for bad in (np.nan, np.inf):
        v = _vecs(3)
        v[0, 0] = bad
        with pytest.raises(ValueError):
            _build("d", RECORDS, _slots(), "obot", "m", v)


@pytest.mark.parametrize(
    "args",
    [
        ("b\nx", ["a"], "t", "ko"),
        ("b", ["a"], "t---", "ko"),
        ("b", ["a"], "t", "k\no"),
        ("b", ["a\n"], "t", "ko"),
        ("b", ["a---b"], "t", "ko"),
        ("b", ["a,b"], "t", "ko"),
    ],
)
def test_render_bot_rejects_header_injection(args):
    with pytest.raises(ValueError):
        render_bot(*args, "p")


def test_render_bot_header():
    out = render_bot("bot1", ["a", "b"], "친절", "ko", "You help.")
    assert out == {
        "obot_rag/bots/bot1.md": (
            "---\nslug: bot1\ndocuments: a, b\ntone: 친절\nlanguage: ko\n---\nYou help.\n"
        )
    }


def test_no_key_values_rendered():
    out = render_document("doc", "f.json", _slots(), "https://o.example")
    out.update(render_bot("b", ["doc"], "t", "ko", "p"))
    assert not [k for k, v in out.items() if KEY_LIKE.search(v)]


@pytest.mark.parametrize("bad", ["../../app/main", "A", "a--b", "", "-a", "a/b"])
def test_slugs_must_be_kebab_case(bad):
    with pytest.raises(ValueError, match="slug"):
        render_document(bad, "f.json", _slots(), "https://o.example")
    with pytest.raises(ValueError, match="slug"):
        _build(bad, RECORDS, _slots(), "user", None, None)
    with pytest.raises(ValueError, match="slug"):
        render_bot(bad, ["doc"], "t", "ko", "p")
    with pytest.raises(ValueError, match="slug"):
        render_bot("b", ["doc", bad], "t", "ko", "p")


def test_render_bot_rejects_key_like_system_prompt():
    key = "sk-" + "abcdefgh" + "12345678"
    with pytest.raises(ValueError, match="system_prompt") as e:
        render_bot("b", ["doc"], "t", "ko", f"Use {key} please")
    assert key not in str(e.value)


@pytest.mark.parametrize(
    ("docs", "tone", "language"),
    [([], "t", "ko"), (["a", "a"], "t", "ko"), (["a"], " ", "ko"), (["a"], "t", "")],
)
def test_render_bot_rejects_empty_or_duplicate_values(docs, tone, language):
    with pytest.raises(ValueError):
        render_bot("b", docs, tone, language, "p")
