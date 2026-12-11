import importlib.util
from pathlib import Path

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
    assert pieces[1] == "sku: 1\n" + text[900:1900]
    assert pieces[2] == "sku: 1\n" + text[1800:2500]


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
