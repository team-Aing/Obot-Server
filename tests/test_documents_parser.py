import json
import time

import pytest

from app.documents.parser import ParseError, detect_format, flatten, parse_file


def _write(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data if isinstance(data, bytes) else data.encode())
    return p


def test_json_array_and_single_array_object(tmp_path):
    rows = [{"a": {"b": 1}, "n": "x"}]
    assert parse_file(_write(tmp_path, "a.json", json.dumps(rows)), "json") == [
        {"a.b": 1, "n": "x"}
    ]
    wrapped = json.dumps({"meta": 1, "items": rows})
    assert parse_file(_write(tmp_path, "b.json", wrapped), "json") == [{"a.b": 1, "n": "x"}]


@pytest.mark.parametrize("text", ['{"a": [{"x": 1}], "b": [{"y": 2}]}', "3", '"s"', "{bad"])
def test_json_two_arrays_scalar_or_broken_is_invalid(tmp_path, text):
    with pytest.raises(ParseError) as e:
        parse_file(_write(tmp_path, "a.json", text), "json")
    assert e.value.code == "INVALID_FILE" and e.value.message


def test_json_non_object_item_names_index(tmp_path):
    with pytest.raises(ParseError, match="2번째"):
        parse_file(_write(tmp_path, "a.json", '[{"a": 1}, 3]'), "json")


def test_jsonl_blank_lines_ok_bad_line_names_line(tmp_path):
    ok = '{"a": 1}\n\n{"a": 2}\n'
    assert parse_file(_write(tmp_path, "a.jsonl", ok), "jsonl") == [{"a": 1}, {"a": 2}]
    with pytest.raises(ParseError, match="3번째 줄"):
        parse_file(_write(tmp_path, "b.jsonl", '{"a": 1}\n\n{bad}\n'), "jsonl")
    with pytest.raises(ParseError, match="1번째 줄"):
        parse_file(_write(tmp_path, "c.jsonl", "[1]\n"), "jsonl")


def test_csv_utf8_bom_and_cp949(tmp_path):
    text = "이름,가격\n사과,1000\n"
    expected = [{"이름": "사과", "가격": 1000}]
    assert parse_file(_write(tmp_path, "a.csv", text.encode("utf-8-sig")), "csv") == expected
    assert parse_file(_write(tmp_path, "b.csv", text.encode("cp949")), "csv") == expected


def test_csv_codes_keep_leading_zero_and_empty_is_none(tmp_path):
    rows = parse_file(_write(tmp_path, "a.csv", "zip,v\n01234,1.5\n,\n"), "csv")
    assert rows == [{"zip": "01234", "v": 1.5}, {"zip": None, "v": None}]


def test_csv_extra_cells_invalid(tmp_path):
    with pytest.raises(ParseError, match="3번째 줄"):
        parse_file(_write(tmp_path, "a.csv", "a,b\n1,2\n1,2,3\n"), "csv")


@pytest.mark.parametrize(
    ("fmt", "text", "name"),
    [
        ("csv", "가격,이름,가격\n1,a,2\n", "열 이름이 겹쳐요: ‘가격’"),
        ("json", '[{"a": {"b": 1}, "a.b": 2}]', "필드 이름이 겹쳐요: ‘a.b’"),
        ("jsonl", '{"a": 1, "a": 2}\n', "필드 이름이 겹쳐요: ‘a’"),
        ("csv", "a,,\n1,2,\n", "이름이 없는 열"),
    ],
)
def test_data_that_would_be_lost_is_rejected(tmp_path, fmt, text, name):
    with pytest.raises(ParseError, match=name):
        parse_file(_write(tmp_path, f"a.{fmt}", text), fmt)


def test_wide_csv_headers_stay_fast_and_messages_short(tmp_path):
    commas = _write(tmp_path, "a.csv", "a" + "," * 100_000 + "\n1\n")
    start = time.monotonic()
    assert parse_file(commas, "csv") == [{"a": 1}]
    assert time.monotonic() - start < 5  # quadratic lookups took minutes
    names = ",".join(f"c{i}" for i in range(50))
    with pytest.raises(ParseError, match="외 45개"):
        parse_file(_write(tmp_path, "b.csv", f"{names},{names}\n1\n"), "csv")


def test_csv_empty_unnamed_columns_are_dropped(tmp_path):
    path = _write(tmp_path, "a.csv", "a,b,,\n1,x,,\n2\n")
    assert parse_file(path, "csv") == [{"a": 1, "b": "x"}, {"a": 2, "b": None}]
    one = _write(tmp_path, "b.csv", ",a\n0,x\n")  # pandas index column: kept as before
    assert parse_file(one, "csv") == [{"": 0, "a": "x"}]


@pytest.mark.parametrize(
    ("name", "fmt", "text"),
    [("a.json", "json", "[]"), ("a.csv", "csv", "a,b\n"), ("a.jsonl", "jsonl", "\n\n")],
)
def test_empty_files_invalid(tmp_path, name, fmt, text):
    with pytest.raises(ParseError, match="레코드가 없어요"):
        parse_file(_write(tmp_path, name, text), fmt)


def test_undecodable_is_invalid(tmp_path):
    with pytest.raises(ParseError):
        parse_file(_write(tmp_path, "a.json", b"\xff\xfe\x00["), "json")


def test_arrays_kept_as_json_strings():
    assert flatten({"t": [1, "가"], "o": {"p": {"q": None}}}) == {"t": '[1, "가"]', "o.p.q": None}


def test_detect_format():
    assert detect_format("A.CSV") == "csv"
    assert detect_format("x.jsonl") == "jsonl"
    assert detect_format("notes.txt") is None
    assert detect_format("noext") is None


def test_progress_reaches_100(tmp_path):
    seen = []
    parse_file(_write(tmp_path, "a.jsonl", '{"a": 1}\n' * 50), "jsonl", seen.append)
    assert seen and seen[-1] == 100 and seen == sorted(seen)
