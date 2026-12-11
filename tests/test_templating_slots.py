import copy

import pytest

from app import templating as t

RECORDS = [{"id": i, "name": f"n{i}", "price": {"amount": i}, "cost": str(i)} for i in range(100)]
RECORDS = [
    {"id": r["id"], "name": r["name"], "price.amount": r["price"]["amount"], "cost": r["cost"]}
    for r in RECORDS
]


def base() -> t.DocSlots:
    return t.DocSlots(
        config=t.ConfigSlots(
            id_field="id",
            text_fields=["name"],
            numeric_fields=["cost"],
            filter_fields=["name"],
            display_fields=["name", "cost"],
            doc_summary="상품 목록",
            default_top_k=5,
            query_task="Find products",
        ),
        chunking=t.ChunkingSlots(
            strategy="record", max_chars=1000, overlap=0, record_template="{name} {price.amount}"
        ),
        prompt=t.PromptSlots(
            service_context="쇼핑몰",
            description="상품 데이터",
            answer_rules=["짧게 답해"],
            aggregate_hint="",
        ),
        routing=t.RoutingSlots(
            search_examples=["a 찾아줘", "b 찾아줘", "c 찾아줘"],
            aggregate_examples=["몇 개야?", "합계는?", "평균은?"],
        ),
    )


def errs(mutate, records=RECORDS):
    s = copy.deepcopy(base())
    mutate(s)
    return t.validate_slots(s, records)


def has(mutate, sub, records=RECORDS):
    assert any(sub in e for e in errs(mutate, records)), errs(mutate, records)


def test_baseline_valid():
    assert t.validate_slots(base(), RECORDS) == []
    assert t.chunker.PLACEHOLDER and t.TEMPLATE_VERSION == "1.0.0"


@pytest.mark.parametrize(
    "name", ["text_fields", "numeric_fields", "filter_fields", "display_fields"]
)
def test_unknown_field(name):
    has(lambda s: setattr(s.config, name, ["nope"]), "unknown field")


def numeric_records(n):
    return [{"v": 1 if i < n else "abc"} for i in range(100)]


def test_numeric_ratio():
    def m(s):
        s.config.numeric_fields = ["v"]
        s.config.id_field = None

    has(m, "numeric", numeric_records(94))
    assert not any("95%" in e for e in errs(m, numeric_records(95)))


def test_id_field():
    dup = [{"id": 1, "name": "a"}, {"id": 1, "name": "b"}]
    none = [{"id": 1, "name": "a"}, {"id": None, "name": "b"}]

    def m(s):
        s.config.text_fields = ["name"]
        s.config.numeric_fields = []
        s.config.display_fields = ["name"]
        s.config.filter_fields = []
        s.chunking.record_template = "{name}"

    has(m, "duplicate", dup)
    has(m, "missing", none)

    def m2(s):
        m(s)
        s.config.id_field = None

    assert errs(m2, dup) == []


@pytest.mark.parametrize("k", [2, 21])
def test_top_k(k):
    has(lambda s: setattr(s.config, "default_top_k", k), "default_top_k")


@pytest.mark.parametrize("v", [199, 4001])
def test_max_chars_bad(v):
    has(lambda s: setattr(s.chunking, "max_chars", v), "max_chars")


@pytest.mark.parametrize("v", [200, 4000])
def test_max_chars_ok(v):
    assert errs(lambda s: setattr(s.chunking, "max_chars", v)) == []


@pytest.mark.parametrize("v", [-1, 1000])
def test_overlap(v):
    has(lambda s: setattr(s.chunking, "overlap", v), "overlap")


@pytest.mark.parametrize("tpl", ["{nope}", "{name!r}", "{name:>10}", "{name.__class__}"])
def test_template_bad(tpl):
    has(lambda s: setattr(s.chunking, "record_template", tpl), "record_template")


def test_template_dotted_ok():
    assert errs(lambda s: setattr(s.chunking, "record_template", "{price.amount}")) == []


PROSE = [
    ("prompt", "service_context", 501),
    ("prompt", "description", 1001),
    ("config", "doc_summary", 301),
    ("prompt", "aggregate_hint", 501),
    ("config", "query_task", 301),
]


@pytest.mark.parametrize("obj,attr,n", PROSE)
def test_prose_limits(obj, attr, n):
    has(lambda s: setattr(getattr(s, obj), attr, "가" * n), attr)
    assert errs(lambda s: setattr(getattr(s, obj), attr, "가" * (n - 1))) == []


def test_rule_limits():
    has(lambda s: setattr(s.prompt, "answer_rules", ["x"] * 11), "answer_rules")
    has(lambda s: setattr(s.prompt, "answer_rules", ["x" * 201]), "answer_rules")


@pytest.mark.parametrize("bad", ["{{ x }}", "{% if %}", "{# c #}"])
def test_jinja_rejected(bad):
    has(lambda s: setattr(s.prompt, "service_context", bad), "template syntax")


@pytest.mark.parametrize(
    "key",
    [
        "sk-" + "a" * 20,
        "obk_" + "live_x",
        "gh" + "p_x",
        "github_" + "pat_x",
        "AKIA" + "A" * 16,
        "a1" * 16,
    ],
)
def test_key_like_rejected(key):
    has(lambda s: setattr(s.prompt, "description", f"see {key} ok"), "secret")


def test_korean_prose_ok():
    assert (
        errs(lambda s: setattr(s.prompt, "description", "학교 급식 메뉴를 알려주는 챗봇입니다."))
        == []
    )


@pytest.mark.parametrize(
    "items", [["a", "b"], ["x"] * 9, ["y" * 201, "b", "c"], ["SELECT name FROM t", "b", "c"]]
)
def test_routing_bad(items):
    has(lambda s: setattr(s.routing, "search_examples", items), "routing")


DEFAULT_CASES = {
    "csv": [{"name": f"n{i}", "age": str(i), "city": "서울"} for i in range(10)],
    "nested": [{"name": f"n{i}", "price.amount": i} for i in range(10)],
    "idless": [{"title": f"t{i}"} for i in range(5)],
    "ragged": [{"a": 1, "b": "x"}, {"a": 2}, {"c": "z"}],
}


@pytest.mark.parametrize("key", DEFAULT_CASES)
def test_defaults_validate(key):
    r = DEFAULT_CASES[key]
    d = t.default_slots(r, "x.csv")
    assert t.validate_slots(d, r) == []
    assert d.config_source == "default"


def test_default_id_detection():
    uniq = [{"product_id": i, "n": "a"} for i in range(3)]
    dup = [{"id": 1, "n": "a"}, {"id": 1, "n": "b"}]
    assert t.default_slots(uniq, "f").config.id_field == "product_id"
    assert t.default_slots(dup, "f").config.id_field is None


def test_assign_ids():
    r = [{"k": "a"}, {"k": "b"}]
    assert [x["_id"] for x in t.assign_ids(r, "k")] == ["a", "b"]
    assert [x["_id"] for x in t.assign_ids(r, None)] == ["0", "1"]
    assert "_id" not in r[0]


def test_record_fields_and_is_number():
    assert t.record_fields([{"_id": "0", "b": 1}, {"a": 2, "b": 3}]) == ["_id", "b", "a"]
    assert t.is_number("12000") and t.is_number(1.5)
    assert not (t.is_number(True) or t.is_number("nan") or t.is_number("x") or t.is_number(None))


def test_is_number_huge_int():
    assert t.is_number(10**400) is False


@pytest.mark.parametrize(
    "name",
    [
        "a1" * 20 + ".csv",
        "{{ x }}.csv",
        "{% if %}.json",
        "{# c #}.jsonl",
        "가" * 500,
        "sk-" + "a" * 20,
        "",
    ],
)
def test_defaults_sanitize_filename(name):
    r = [{"name": "a"}, {"name": "b"}]
    assert t.validate_slots(t.default_slots(r, name), r) == []


@pytest.mark.parametrize("field", ["ID", "userId", "UserID", "user_id", "id"])
def test_default_id_case_insensitive(field):
    r = [{field: 1, "n": "a"}, {field: 2, "n": "b"}]
    assert t.default_slots(r, "f").config.id_field == field
    assert t.default_slots([{field: 1}, {field: None}], "f").config.id_field is None


@pytest.mark.parametrize("field", ["paid", "valid", "android", "Paid", "PAID"])
def test_default_id_rejects_words_ending_in_id(field):
    r = [{field: 1, "n": "a"}, {field: 2, "n": "b"}]
    assert t.default_slots(r, "f").config.id_field is None


def test_record_template_prose_checks():
    has(lambda s: setattr(s.chunking, "record_template", "{name} " + "x" * 2000), "longer than")
    has(lambda s: setattr(s.chunking, "record_template", "{{ name }}"), "template syntax")
    key = "sk-" + "abcdefgh" + "12345678"
    has(lambda s: setattr(s.chunking, "record_template", f"{{name}} {key}"), "secret key")


def test_record_split_requires_id_placeholder():
    def split(tpl):
        def mutate(s):
            s.chunking.strategy = "record_split"
            s.chunking.record_template = tpl

        return mutate

    has(split("{name}"), "{id}")
    assert errs(split("id: {id}\n{name}")) == []
    no_id = split("{name}")
    assert errs(lambda s: (no_id(s), setattr(s.config, "id_field", None))) == []
    assert errs(lambda s: setattr(s.chunking, "strategy", "field_group")) == []


def test_default_long_records_use_record_split():
    records = [{"id": "a", "body": "x" * 30000}, {"id": "b", "body": "short"}]
    d = t.default_slots(records, "f.json")
    assert d.chunking.strategy == "record_split"
    assert t.validate_slots(d, records) == []
    chunks = t.chunk_records(t.assign_ids(records, d.config.id_field), d)
    prefix = len("id: a\n")
    assert len(chunks) > 30 and all(len(c["text"]) <= d.chunking.max_chars + prefix for c in chunks)
    assert t.default_slots(DEFAULT_CASES["csv"], "f").chunking.strategy == "record"


def test_record_strategy_rejects_records_over_max_chars():
    records = [{"id": "a", "body": "y" * 30000}, {"id": "b", "body": "short"}]
    d = t.default_slots(records, "f.json")
    d.chunking.strategy = "record"
    assert t.validate_slots(d, records) == [
        "chunking.strategy: record produces chunks over max_chars; use record_split"
    ]
    d.chunking.strategy = "field_group"
    assert t.validate_slots(d, records) == []


def test_user_id_field_is_used_as_record_id():
    records = [{"_id": "x", "name": "a"}, {"_id": "y", "name": "b"}]
    d = t.default_slots(records, "f.json")
    assert d.config.id_field == "_id"
    assert t.validate_slots(d, records) == []
    recs, _ = t.prepare_index(records, d)
    assert [r["_id"] for r in recs] == ["x", "y"]
    d.config.id_field = "name"
    assert 'config.id_field: records already have "_id"; use "_id"' in t.validate_slots(d, records)
    with pytest.raises(ValueError, match='set config.id_field to "_id"'):
        t.assign_ids(records, "name")


@pytest.mark.parametrize(
    ("records", "problem"),
    [
        ([{"_id": "x", "n": "a"}, {"n": "b"}], "missing"),
        ([{"_id": "x", "n": "a"}, {"_id": "x", "n": "b"}], "duplicate"),
        ([{"_id": {"$oid": "x"}, "n": "a"}, {"_id": "x", "n": "b"}], "duplicate"),
    ],
)
def test_bad_user_ids_fail_index_build(records, problem):
    with pytest.raises(ValueError, match=f"has {problem} values"):
        t.prepare_index(records, t.default_slots(records, "f.json"))


def test_mongodb_oid_is_unwrapped():
    records = [{"_id": {"$oid": "65ab"}, "n": "a"}]
    recs, _ = t.prepare_index(records, t.default_slots(records, "f.json"))
    assert recs[0]["_id"] == "65ab"


def test_duplicate_user_id_is_a_validation_error():
    records = [{"_id": "x", "name": "a"}, {"_id": "x", "name": "b"}]
    d = t.default_slots(records, "f.json")
    assert "config.id_field: '_id' has duplicate values" in t.validate_slots(d, records)


def test_errors_keep_section_order():
    def break_all(s):
        s.config.text_fields, s.config.numeric_fields = ["nope"], ["name"]
        s.config.id_field, s.config.default_top_k, s.config.doc_summary = "zzz", 2, "x" * 301
        s.chunking.max_chars, s.chunking.overlap = 100, 100
        s.chunking.record_template = "{bad} {{x}}"
        s.prompt.service_context, s.prompt.answer_rules = "{{a}}", ["r"] * 11
        s.routing.search_examples = ["select a from b"]

    assert errs(break_all) == [
        "config.text_fields: unknown field 'nope'",
        "config.numeric_fields: 'name' is less than 95% numeric",
        "config.id_field: unknown field 'zzz'",
        "config.default_top_k: must be between 3 and 20",
        "chunking.max_chars: must be between 200 and 4000",
        "chunking.overlap: must be >= 0 and less than max_chars",
        "chunking.record_template: unknown field 'bad'",
        "chunking.record_template: unknown field 'x'",
        "chunking.record_template: template syntax not allowed",
        "prompt.service_context: template syntax not allowed",
        "config.doc_summary: longer than 300 chars",
        "prompt.answer_rules: at most 10 rules",
        "routing.search_examples: needs 3 to 8 items",
        "routing.search_examples[0]: must not contain SQL",
    ]
