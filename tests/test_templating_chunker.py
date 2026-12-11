import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).parent.parent / "templates/obot_rag/fixed/chunker.py"
_spec = importlib.util.spec_from_file_location("obot_chunker", _PATH)
chunker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chunker)


def test_record_strategy():
    ch = {
        "strategy": "record",
        "max_chars": 1000,
        "overlap": 0,
        "record_template": "이름: {name}\n가격: {price.amount}",
    }
    rec = {"_id": "1", "name": "사과", "price.amount": 1000}
    assert chunker.chunk_record(rec, "1", ch, {"id_field": None}) == ["이름: 사과\n가격: 1000"]


def test_missing_and_none_render_empty():
    assert chunker.render_template("이름: {name}", {"name": None}) == "이름: "
    assert chunker.render_template("이름: {name}", {}) == "이름: "


def test_record_split_windows_and_id_prefix():
    text = "".join(chr(0xAC00 + i % 1000) for i in range(2500))
    ch = {"strategy": "record_split", "max_chars": 1000, "overlap": 100, "record_template": "{t}"}
    pieces = chunker.chunk_record({"_id": "1", "t": text}, "1", ch, {"id_field": "sku"})
    assert len(pieces) == 3
    assert pieces[0] == text[:1000]
    assert pieces[1] == "sku: 1\n" + text[900:1893]  # 1000 - len("sku: 1\n") chars
    assert pieces[2] == "sku: 1\n" + text[1793:2500]


@pytest.mark.parametrize(("max_chars", "overlap"), [(200, 0), (200, 150), (200, 199), (1000, 100)])
def test_record_split_chunks_fit_max_chars_and_cover_text(max_chars, overlap):
    text = "".join(chr(0xAC00 + i) for i in range(3000))  # unique chars: find() is exact
    ch = {"strategy": "record_split", "max_chars": max_chars, "overlap": overlap}
    ch["record_template"] = "{t}"
    prefix = "sku: 1\n"
    pieces = chunker.chunk_record({"_id": "1", "t": text}, "1", ch, {"id_field": "sku"})
    assert all(len(p) <= max_chars for p in pieces)
    assert all(p.startswith(prefix) for p in pieces[1:]) and pieces[-1].endswith(text[-5:])
    covered = set(range(len(pieces[0])))
    for p in pieces[1:]:
        start = text.find(p.removeprefix(prefix))
        covered |= set(range(start, start + len(p) - len(prefix)))
    assert covered == set(range(len(text)))


def test_field_group():
    ch = {"strategy": "field_group", "max_chars": 1000, "overlap": 0}
    cfg = {"id_field": "sku", "text_fields": ["title", "body", "note"]}
    rec = {"_id": "1", "title": "T", "body": "B", "note": ""}
    assert chunker.chunk_record(rec, "1", ch, cfg) == ["sku: 1\ntitle: T", "sku: 1\nbody: B"]


def test_id_prefix_without_id_field():
    ch = {"strategy": "record_split", "max_chars": 200, "overlap": 0, "record_template": "{t}"}
    pieces = chunker.chunk_record({"_id": "3", "t": "x" * 300}, "3", ch, {"id_field": None})
    assert pieces[1].startswith("_id: 3\n")


def test_chunk_records_indexes():
    ch = {"strategy": "record", "max_chars": 1000, "overlap": 0, "record_template": "{a}"}
    out = chunker.chunk_records(
        [{"_id": "x", "a": "1"}, {"_id": "y", "a": ""}, {"_id": "z", "a": "3"}], ch, {}
    )
    assert out == [{"i": 0, "record_id": "x", "text": "1"}, {"i": 1, "record_id": "z", "text": "3"}]


@pytest.mark.parametrize(
    ("record_id", "max_chars", "overlap"), [("x" * 64, 200, 150), ("y" * 300, 200, 0)]
)
def test_record_split_long_prefix_keeps_chunk_count_linear(record_id, max_chars, overlap):
    text = "가" * 4000
    ch = {"strategy": "record_split", "max_chars": max_chars, "overlap": overlap}
    ch["record_template"] = "{t}"
    pieces = chunker.chunk_record({"t": text}, record_id, ch, {"id_field": "sku"})
    assert all(len(p) <= max_chars for p in pieces)
    assert len(pieces) <= 4 * len(text) // max_chars + 2
