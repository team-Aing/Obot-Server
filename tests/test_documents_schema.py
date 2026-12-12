from app.documents.schema import analyze


def _rows():
    return [
        {
            "sku": f"P{i:03d}",
            "price": 1000 + i,
            "date": f"2026-01-{i % 28 + 1:02d}",
            "cat": ["과일", "채소"][i % 2],
            "desc": f"설명 {i} " + "긴 텍스트 " * 5,
        }
        for i in range(30)
    ]


def test_types():
    types = {f.name: f.type for f in analyze(_rows()).fields}
    assert types == {
        "sku": "id",
        "price": "number",
        "date": "date",
        "cat": "category",
        "desc": "text",
    }


def test_null_rate_and_distinct():
    s = analyze([{"a": 1}, {"a": None}, {"b": 2}])
    a = next(f for f in s.fields if f.name == "a")
    assert (s.records, a.null_rate, a.distinct) == (3, 0.667, 1)


def test_field_order_first_seen():
    assert [f.name for f in analyze([{"b": 1}, {"a": 1, "b": 2}]).fields] == ["b", "a"]


def test_user_id_is_id():
    s = analyze([{"_id": "x", "n": 1}, {"_id": "y", "n": 1}])
    assert s.fields[0].type == "id"
