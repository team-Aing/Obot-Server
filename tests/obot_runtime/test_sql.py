import importlib
import json
import sqlite3

import pytest

from tests.obot_runtime.obot_pkg import build_package, import_fresh


class FakeLLM:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, system, messages, json_mode=False):
        self.calls.append((system, list(messages)))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _load(tmp_path, docs):
    build_package(tmp_path, docs, mode="user")
    m = import_fresh(tmp_path)
    for n in ("llm", "sql_agent", "query_router", "retriever", "embed_client"):
        setattr(m, n, importlib.import_module(f"obot_rag.{n}"))
    return m, list(m.loader.load_docs(tmp_path / "obot_rag").values())


def _db(tmp_path, docs, numeric=("price",)):
    m, loaded = _load(tmp_path, docs)
    for d in loaded:  # default slots do not guess numeric from CSV strings
        d.config["numeric_fields"] = [f for f in numeric if f in d.records[0]]
    return m, m.sql_agent.Database(loaded)


NUM = [{"id": "a", "name": "x", "price": v} for v in ("12000", "9000", "n/a")]


def test_denied_statements(tmp_path):
    m, db = _db(tmp_path, {"t": ("t.json", [{"id": "a", "name": "x"}])})
    for sql in (
        'DELETE FROM "t"',
        'UPDATE "t" SET name = 1',
        'PRAGMA table_info("t")',
        "ATTACH ':memory:' AS x",
        'SELECT 1; DROP TABLE "t"',
        "CREATE TABLE z(a)",
    ):
        with pytest.raises(m.sql_agent.SQLError):
            db.run(sql)
    assert db.run('SELECT name FROM "t"') == [{"name": "x"}]


def test_multi_statement_payload_and_denied_functions(tmp_path):
    m, db = _db(tmp_path, {"d": ("d.json", NUM)})
    for sql in ("SELECT 1) ; SELECT (1", "SELECT zeroblob(10)", "SELECT PRINTF('%d', 1)"):
        with pytest.raises(m.sql_agent.SQLError):
            db.run(sql)
    assert db.run('SELECT count(*) AS n, max(price) AS x FROM "d"') == [{"n": 3, "x": 12000.0}]


def test_describe_truncates_samples(tmp_path):
    m, db = _db(tmp_path, {"d": ("d.json", [{"id": "a", "name": "x" * 500}])})
    text = db.description
    assert "x" * 200 in text and "x" * 201 not in text


def test_row_cap(tmp_path):
    rows = [{"id": str(i), "name": "n"} for i in range(250)]
    m, db = _db(tmp_path, {"d": ("d.json", rows)})
    assert len(db.run('SELECT * FROM "d"')) == 100
    assert len(db.run('SELECT * FROM "d" -- trailing comment')) == 100


def test_csv_numeric_strings_aggregate(tmp_path):
    recs = [{"id": "a", "name": "x", "price": v} for v in ("12000", "9000", "n/a")]
    recs += [{"id": "b", "name": "y", "price": True}, {"id": "c", "name": "z", "price": 10**400}]
    m, db = _db(tmp_path, {"d": ("d.json", recs)})
    assert db.run('SELECT MAX(price) AS m FROM "d"') == [{"m": 12000.0}]
    assert db.run('SELECT COUNT(*) AS n FROM "d" WHERE price IS NULL')[0]["n"] == 3


def test_odd_field_names(tmp_path):
    recs = [{"id": "a", "price.amount": 5, "상품 명": "펜", 'a"b': "q"}]
    m, db = _db(tmp_path, {"d": ("d.json", recs)})
    cols = {c for r in db.run('SELECT * FROM "d"') for c in r}
    assert {"price.amount", "상품 명", 'a"b'} <= cols
    rows = db.run('SELECT "상품 명" AS n, "a""b" AS q FROM "d"')
    assert rows == [{"n": "펜", "q": "q"}]


def test_ragged_records_null(tmp_path):
    recs = [{"id": "a", "name": "x", "tag": "t"}, {"id": "b", "name": "y"}]
    m, db = _db(tmp_path, {"d": ("d.json", recs)})
    assert db.run('SELECT tag FROM "d" ORDER BY id') == [{"tag": "t"}, {"tag": None}]


def test_bot_db_one_table_per_doc(tmp_path):
    m, db = _db(
        tmp_path,
        {
            "a": ("a.json", [{"id": "1", "name": "x"}]),
            "b": ("b.json", [{"id": "1", "name": "y"}]),
        },
    )
    rows = db.run('SELECT a.name AS an, b.name AS bn FROM "a" a JOIN "b" b ON a.id = b.id')
    assert rows == [{"an": "x", "bn": "y"}]


def test_describe_lists_columns_and_samples(tmp_path):
    m, db = _db(tmp_path, {"d": ("d.json", NUM)})
    text = db.description
    assert '"price" REAL' in text and '"name" TEXT' in text and "12000" in text


def test_recursive_cte_denied_and_runaway_query_times_out(tmp_path, monkeypatch):
    rows = [{"id": str(i), "name": "n"} for i in range(250)]
    m, db = _db(tmp_path, {"d": ("d.json", rows)})
    with pytest.raises(m.sql_agent.SQLError):
        db.run("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT x FROM c")
    assert db.run("WITH w AS (SELECT 1 AS x) SELECT x FROM w") == [{"x": 1}]
    monkeypatch.setattr(m.sql_agent, "TIMEOUT_S", 0.2)
    heavy = 'SELECT COUNT(*) FROM "d" a, "d" b, "d" c, "d" e'
    with pytest.raises(m.sql_agent.SQLError, match="interrupted"):
        db.run(heavy)


ROUTE_DOCS = {"d": ("d.json", NUM)}


@pytest.mark.parametrize(
    ("reply", "want"),
    [
        ('```json\n{"route": "aggregate"}\n```', "aggregate"),
        ("I think it is aggregate", "search"),
        ('{"route": "x"}', "search"),
        ('{"route": "aggregate"}', "aggregate"),
        ("[1]", "search"),
    ],
)
def test_route_fallbacks(tmp_path, reply, want):
    m, docs = _load(tmp_path, ROUTE_DOCS)
    assert m.query_router.route(FakeLLM(reply), "how many?", docs) == want


def test_route_llm_error_and_examples(tmp_path):
    m, docs = _load(tmp_path, ROUTE_DOCS)
    assert m.query_router.route(FakeLLM(m.llm.LLMError("boom")), "q", docs) == "search"
    llm = FakeLLM('{"route": "search"}')
    m.query_router.route(llm, "q", docs)
    system, messages = llm.calls[0]
    assert docs[0].routing["aggregate_examples"][0] in system + messages[0]["content"]


def test_query_retry_then_none(tmp_path):
    m, db = _db(tmp_path, {"d": ("d.json", NUM)})
    bad = json.dumps({"sql": "SELECT nope FROM d"})
    llm = FakeLLM(bad, bad)
    assert m.sql_agent.query(llm, "q", db) is None
    assert "no such column" in llm.calls[1][1][-1]["content"]
    good = json.dumps({"sql": 'SELECT COUNT(*) AS n FROM "d"'})
    llm = FakeLLM("```json\n" + bad + "\n```", good)
    assert m.sql_agent.query(llm, "q", db) == ('SELECT COUNT(*) AS n FROM "d"', [{"n": 3}])
    assert m.sql_agent.query(FakeLLM("nope", '{"sql": 5}'), "q", db) is None


def test_amplifying_functions_denied_and_length_limited(tmp_path):
    rows = [{"id": str(i), "name": "n"} for i in range(50)]
    m, db = _db(tmp_path, {"d": ("d.json", rows)})
    for sql in (
        "SELECT replace(replace(name, 'n', name || name), 'n', name || name) FROM \"d\"",
        'SELECT group_concat(a.name) FROM "d" a, "d" b, "d" c',
        'SELECT hex(name) FROM "d"',
        "SELECT string_agg(name, ',') FROM \"d\"",
    ):
        with pytest.raises(m.sql_agent.SQLError):
            db.run(sql)
    agg = 'SELECT count(*) AS n, min(id) AS lo, max(length(name)) AS w FROM "d"'
    assert db.run(agg) == [{"n": 50, "lo": "0", "w": 1}]
    if hasattr(db._conn, "getlimit"):  # Python >= 3.11
        assert db._conn.getlimit(sqlite3.SQLITE_LIMIT_LENGTH) == 1_000_000


def _doubling_cte(levels: int) -> str:
    # non-recursive: each level doubles the previous string; 19 levels from "a" = 512 KiB
    ctes = ["c0(x) AS (SELECT 'a')"]
    ctes += [f"c{i}(x) AS (SELECT x || x FROM c{i - 1})" for i in range(1, levels + 1)]  # noqa: S608
    return f"WITH {', '.join(ctes)} SELECT length(x) AS n FROM c{levels}"  # noqa: S608


def test_function_allowlist_and_nesting_cap(tmp_path):
    rows = [{"id": str(i), "name": "n", "day": "2026-12-0" + str(i % 9 + 1)} for i in range(20)]
    m, db = _db(tmp_path, {"d": ("d.json", rows)})
    for sql in (
        'SELECT json_group_array(a.name) FROM "d" a, "d" b',
        "SELECT char(65)",
        "SELECT unicode('a')",
        _doubling_cte(19),
    ):
        with pytest.raises(m.sql_agent.SQLError):
            db.run(sql)
    assert db.run(_doubling_cte(3)) == [{"n": 8}]
    assert db.run('SELECT date("day") AS d FROM "d" WHERE "id" = \'0\'') == [{"d": "2026-12-01"}]


def test_common_queries_still_allowed(tmp_path):
    m, db = _db(tmp_path, {"d": ("d.json", [*NUM, {"id": "b", "name": "y", "price": "500"}])})
    assert db.run(
        "SELECT name, COUNT(*) AS c, SUM(price) AS s, AVG(price) AS a, MAX(price) AS x "
        "FROM \"d\" WHERE name LIKE '%' GROUP BY name ORDER BY name"
    ) == [
        {"name": "x", "c": 3, "s": 21000.0, "a": 10500.0, "x": 12000.0},
        {"name": "y", "c": 1, "s": 500.0, "a": 500.0, "x": 500.0},
    ]
    sub = 'SELECT n FROM (SELECT COUNT(*) AS n FROM (SELECT * FROM "d" WHERE price > 1000))'
    assert db.run(sub) == [{"n": 2}]
    assert db.run("SELECT date('2026-12-11 10:00') AS d, upper(name) AS u FROM \"d\" LIMIT 1") == [
        {"d": "2026-12-11", "u": "X"}
    ]


def _restricted(db):
    """What Python 3.10 (no Connection.setlimit) gets: the wrapper plus one SELECT core."""
    db._max_selects = 2
    return db


def _kary_chain(k: int, levels: int) -> str:
    sql = 'SELECT "name" AS x FROM "d"'
    for _ in range(levels):
        sql = f"SELECT {' || '.join(['x'] * k)} AS x FROM ({sql})"  # noqa: S608
    return sql


def test_restricted_mode_allows_only_flat_queries(tmp_path):
    rows = [{"id": "a", "name": "n", "price": 1}, {"id": "b", "name": "m", "price": 2}]
    m, db = _db(tmp_path, {"d": ("d.json", rows)})
    _restricted(db)
    for sql in (
        "WITH w AS (SELECT 1 AS x) SELECT x FROM w",
        'SELECT n FROM (SELECT COUNT(*) AS n FROM "d")',
        'SELECT RANK() OVER (ORDER BY "price") AS r FROM "d"',  # SQLite adds a subquery
        _kary_chain(30, 4),
    ):
        with pytest.raises(m.sql_agent.SQLError):
            db.run(sql)
    flat = 'SELECT "name", COUNT(*) AS c FROM "d" GROUP BY "name" ORDER BY "name"'
    assert db.run(flat) == [{"name": "m", "c": 1}, {"name": "n", "c": 1}]
    prompt = db.prompt()
    assert "no CTEs, subqueries or window functions" in prompt
    assert "count" in prompt and "rank" not in prompt


def test_sql_length_cap(tmp_path):
    m, db = _db(tmp_path, {"d": ("d.json", NUM)})
    with pytest.raises(m.sql_agent.SQLError, match="4000"):
        db.run('SELECT "name" FROM "d" WHERE "name" = \'' + "x" * 4000 + "'")


def test_window_functions_allowed(tmp_path):
    m, db = _db(tmp_path, {"d": ("d.json", NUM)})
    sql = 'SELECT "id", RANK() OVER (ORDER BY "price" DESC) AS r FROM "d" WHERE "price" > 0'
    assert db.run(sql) == [{"id": "a", "r": 1}, {"id": "a", "r": 2}]


def test_prompt_lists_allowed_functions(tmp_path):
    m, db = _db(tmp_path, {"d": ("d.json", NUM)})
    prompt = db.prompt()
    assert prompt.startswith("You write one SQLite")
    assert "Allowed functions: " + ", ".join(sorted(m.sql_agent._ALLOWED_FUNCTIONS)) in prompt
    assert "row_number" in prompt and "no CTEs" not in prompt


def test_description_built_once_at_construction(tmp_path):
    m, db = _db(tmp_path, {"d": ("d.json", NUM)})
    ran, real_run = [], db.run
    db.run = lambda sql: ran.append(sql) or real_run(sql)
    good = 'SELECT COUNT(*) AS n FROM "d"'
    llm = FakeLLM(json.dumps({"sql": good}))
    assert m.sql_agent.query(llm, "q", db) == (good, [{"n": 3}])
    assert ran == [good] and db.description in llm.calls[0][1][0]["content"]


def _routing_setup(tmp_path, monkeypatch, fail=False):
    """Search examples point along x, aggregate examples along y; counts embedding calls."""
    import numpy as np

    m, docs = _load(tmp_path, ROUTE_DOCS)
    docs[0].routing = {"search_examples": ["찾아줘"], "aggregate_examples": ["몇 개야?"]}
    vec = {"찾아줘": [1.0, 0.0], "몇 개야?": [0.0, 1.0]}
    calls = []

    def fake_embed(texts, mode, config, manifest, query=False):
        calls.append(list(texts))
        if fail:
            raise m.embed_client.EmbeddingError("down")
        return np.asarray([vec[t] for t in texts], dtype=np.float32)

    monkeypatch.setattr(m.query_router.embed_client, "embed", fake_embed)

    def queries(x, y):
        q = np.asarray([x, y], dtype=np.float32)
        return {m.retriever.query_group(docs[0]): q / np.linalg.norm(q)}

    return m, docs, queries, calls


def test_clear_search_question_skips_the_llm(tmp_path, monkeypatch):
    m, docs, queries, calls = _routing_setup(tmp_path, monkeypatch)
    llm = FakeLLM()  # any call would fail: no replies queued
    assert m.query_router.route(llm, "q", docs, queries(1, 0.1)) == "search"
    assert m.query_router.route(llm, "q", docs, queries(1, 0.2)) == "search"
    assert llm.calls == []
    assert len(calls) == 2  # each example list embedded once, then cached


def test_close_call_still_asks_the_llm(tmp_path, monkeypatch):
    m, docs, queries, _ = _routing_setup(tmp_path, monkeypatch)
    llm = FakeLLM('{"route": "aggregate"}')
    assert m.query_router.route(llm, "q", docs, queries(1, 1)) == "aggregate"
    assert len(llm.calls) == 1


def test_aggregate_looking_question_asks_the_llm(tmp_path, monkeypatch):
    m, docs, queries, _ = _routing_setup(tmp_path, monkeypatch)
    llm = FakeLLM('{"route": "aggregate"}')
    assert m.query_router.route(llm, "q", docs, queries(0.1, 1)) == "aggregate"


def test_example_embedding_failure_falls_back_to_the_llm(tmp_path, monkeypatch):
    m, docs, queries, _ = _routing_setup(tmp_path, monkeypatch, fail=True)
    llm = FakeLLM('{"route": "search"}')
    assert m.query_router.route(llm, "q", docs, queries(1, 0)) == "search"
    assert len(llm.calls) == 1


def test_missing_examples_fall_back_to_the_llm(tmp_path, monkeypatch):
    m, docs, queries, _ = _routing_setup(tmp_path, monkeypatch)
    docs[0].routing = {"search_examples": ["찾아줘"]}
    llm = FakeLLM('{"route": "search"}')
    m.query_router.route(llm, "q", docs, queries(1, 0))
    assert len(llm.calls) == 1
