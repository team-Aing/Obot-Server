# Templates + Renderer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship `templates/obot_rag/` (fixed runtime + fill skeletons) and `app/templating.py` (slots, validation, defaults, renderer, index writer) so default slots render into a working chatbot package.

**Architecture:** `templates/obot_rag/fixed/` is a self-contained package (`numpy` + `httpx` only) copied verbatim into user repos; it reads per-document files under `obot_rag/data/{doc_slug}/`. `app/templating.py` is the only server module: Pydantic slot models, validation, defaults, Jinja2 rendering, index file writing; it imports `fixed/chunker.py` by file path so server and user service chunk identically.

**Tech Stack:** Python 3.12 (server), generated code Python ≥ 3.10, FastAPI, Pydantic v2, Jinja2, NumPy, httpx, sqlite3, pytest.

**Spec:** `docs/superpowers/specs/2026-12-11-templates-renderer-design.md` (+ `docs/spec.md` §8–9)

## Global Constraints

- Generated code dependencies: `numpy`, `httpx`, plus what the user already has (`fastapi`, `pydantic`). Nothing else. `REQUIRED_PACKAGES = ["numpy>=1.26", "httpx>=0.27"]`.
- Generated code must run on Python 3.10 (no `type` statements, no 3.11+ stdlib-only APIs).
- `fixed/` files contain no slots and are copied byte-for-byte.
- Claude-produced values only ever land in data files (`config.json`, `chunking.json`, `prompt.md`, `routing.json`), JSON values via `|tojson`.
- SQL safety = `PRAGMA query_only=ON` + authorizer (SELECT/READ/FUNCTION only) + `LIMIT 100`; never keyword matching.
- No key value in any rendered file, log line, or error message. Test fixtures that look like keys are built at runtime (string concatenation) so the repo's secret hook and gitleaks never see a literal.
- Embedding shards: float16, L2-normalized, ≤ 45 MB per file (`45 * 1024 * 1024` bytes incl. header), names `embeddings-000.f16.npy`, …
- Query prefix (obot mode only): `Instruct: {query_task}\nQuery:{question}`.
- RRF k = 60, candidates = `top_k * 4`, history last 10 turns, SQL row cap 100.
- Tests: no network; fakes via `httpx.MockTransport`; ruff clean (`uv run ruff check . && uv run ruff format --check .`).
- Commits: `<type>(templates): <summary>` English, one per task, ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. CSV values are all strings ("12000") — `numeric_fields` check and SQLite REAL columns must coerce numeric strings; non-numeric leftovers in a numeric column become NULL, not a crash. → Task 2 + Task 6 tests.
2. Records with missing keys / `None` values (JSONL with ragged objects) — chunker renders empty, SQLite inserts NULL, BM25 skips. → Task 1 + Task 6 tests.
3. Korean questions against Korean data — BM25 must match with no spaces between words (Hangul bigrams). → Task 5 test.
4. Field names with dots, spaces, or quotes (`price.amount`, `상품 명`, `a"b`) — templates substitute them; SQLite quotes them safely. → Task 1 + Task 6 tests.
5. LLM returns prose around JSON or a code fence on routing/SQL calls — strip fence, fall back to `search`. → Task 6 test.

---

### Task 1: Fixed chunker + server deps + VERSION

**Files:**
- Create: `templates/VERSION` (`1.0.0\n`), `templates/obot_rag/fixed/__init__.py` (empty), `templates/obot_rag/fixed/chunker.py`
- Modify: `pyproject.toml` (add `jinja2>=3.1`, `numpy>=1.26` to dependencies; `uv lock`)
- Test: `tests/test_templating_chunker.py`

**Interfaces:**
- Produces (`chunker.py`, stdlib only, no relative imports):
  - `PLACEHOLDER = re.compile(r"\{([^{}]+)\}")`
  - `render_template(template: str, record: dict) -> str` — replaces `{field}` with `record.get(field)`, `None` → `""`, others `str(v)`.
  - `chunk_record(record: dict, record_id: str, chunking: dict, config: dict) -> list[str]`
  - `chunk_records(records: list[dict], chunking: dict, config: dict) -> list[dict]` → `[{"i": int, "record_id": str, "text": str}, ...]`; `record_id = record["_id"]`. Empty texts are skipped.

- [ ] **Step 1: Write failing tests** (load chunker via `importlib.util.spec_from_file_location`, helper in the test file):
  - `test_record_strategy`: template `"이름: {name}\n가격: {price.amount}"`, record `{"_id":"1","name":"사과","price.amount":1000}` → one chunk `"이름: 사과\n가격: 1000"`.
  - `test_missing_and_none_render_empty`: `{name}` with `name=None` and missing key → `"이름: "`.
  - `test_record_split_windows_and_id_prefix`: text of 2500 chars, `max_chars=1000`, `overlap=100`, `id_field="sku"` → pieces start at offsets 0, 900, 1800; pieces 2+ start with `"sku: 1\n"`; first piece equals `text[:1000]`.
  - `test_field_group`: `text_fields=["title","body"]` → two chunks `"sku: 1\ntitle: …"`, `"sku: 1\nbody: …"`; empty field skipped.
  - `test_id_prefix_without_id_field`: `id_field=None` → prefix `"_id: 3\n"`.
  - `test_chunk_records_indexes`: `i` runs 0..n-1 across records, `record_id` copied.
- [ ] **Step 2:** `uv run pytest tests/test_templating_chunker.py -q` → FAIL (file missing).
- [ ] **Step 3:** Implement chunker. Window step = `max_chars - overlap`; prefix is added on top of the window (pieces may exceed `max_chars` by the prefix length).
- [ ] **Step 4:** Re-run → PASS. `uv run ruff check . && uv run ruff format --check .` clean.
- [ ] **Step 5:** Commit `feat(templates): add fixed record chunker, template version, jinja2 and numpy deps`.

### Task 2: Slot models, validation, defaults

**Files:**
- Create: `app/templating.py`
- Test: `tests/test_templating_slots.py`

**Interfaces:**
- Consumes: `chunker.PLACEHOLDER` (load chunker by path; expose the module object as `app.templating.chunker`).
- Produces:
  - `TEMPLATES_DIR: Path`, `TEMPLATE_VERSION: str` (read from `templates/VERSION`, stripped), `REQUIRED_PACKAGES: list[str]`
  - Pydantic: `ConfigSlots(id_field: str|None, text_fields: list[str], numeric_fields: list[str], filter_fields: list[str], display_fields: list[str], doc_summary: str, default_top_k: int, query_task: str)`; `ChunkingSlots(strategy: Literal["record","record_split","field_group"], max_chars: int, overlap: int, record_template: str)`; `PromptSlots(service_context: str, description: str, answer_rules: list[str], aggregate_hint: str)`; `RoutingSlots(search_examples: list[str], aggregate_examples: list[str])`; `DocSlots(config, chunking, prompt, routing, config_source: Literal["claude","default"] = "claude")`. Models only type-check; range/length rules live in `validate_slots` so Claude retries get every error in one list.
  - `KEY_LIKE: re.Pattern`, `record_fields(records: list[dict]) -> list[str]` — union of keys in first-seen order, excluding `_id`.
  - `is_number(v) -> bool` — int/float (not bool) or str parseable by `float()` and finite.
  - `validate_slots(slots: DocSlots, records: list[dict]) -> list[str]`
  - `default_slots(records: list[dict], filename: str) -> DocSlots`
  - `assign_ids(records: list[dict], id_field: str | None) -> list[dict]` — returns copies with `_id` (`str(record[id_field])` or `str(row_index)`).

- [ ] **Step 1: Write failing tests**, one per rule, each asserting a substring of the returned error and that a valid baseline returns `[]`:
  - unknown field in any field list; `numeric_fields` with 94/100 numeric fails, 95/100 passes; CSV string `"12000"` counts as numeric; `id_field` duplicate fails, `None` value fails, `id_field=None` passes; `default_top_k` 2 and 21 fail.
  - `max_chars` 199/4001 fail, 200/4000 pass; `overlap` -1 and `== max_chars` fail; template `{nope}`, `{name!r}`, `{name:>10}`, `{x.__class__}` (when `x` exists but `x.__class__` doesn't) fail; `{price.amount}` passes when that key exists.
  - prose limits (`service_context` 501, `description` 1001, `doc_summary` 301, `aggregate_hint` 501, `query_task` 301, 11 rules, a 201-char rule); `"{{ x }}"`, `"{% if %}"`, `"{# c #}"` rejected; key-likes built at runtime (`"sk-" + "a"*20`, `"obk_" + "live_x"`, `"gh" + "p_x"`, `"github_" + "pat_x"`, `"AKIA" + "A"*16`, `"a1"*16`) rejected; ordinary Korean prose passes.
  - routing: 2 items fails, 9 fails, 201-char item fails, `"SELECT name FROM t"` fails.
  - `test_defaults_validate`: CSV-like (all strings incl. numeric strings), flattened nested (`price.amount`), id-less records, records with ragged keys → `validate_slots(default_slots(r, "x.csv"), r) == []`, `config_source == "default"`.
  - `test_default_id_detection`: field `product_id` unique → `id_field == "product_id"`; duplicate `id` → `None`.
  - `test_assign_ids`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement. `KEY_LIKE` alternatives: `sk-[A-Za-z0-9_\-]{8,}`, `obk_\w+`, `gh[pos]_\w+`, `github_pat_\w+`, `AKIA[0-9A-Z]{16}`, and `(?=[A-Za-z0-9_\-]*[A-Za-z])(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{32,}`. SQL check: `re.search(r"\bselect\b.*\bfrom\b", s, re.I | re.S)`. Template placeholder name must equal an existing field exactly (so `!r`, `:fmt`, attribute forms fail as unknown fields). Default `record_template`: `"\n".join(f"{f}: {{{f}}}" for f in text_fields + numeric_fields)`. Default prompt/routing (Korean): description `f"{filename} 데이터"`, empty context/hint, no rules; 3 generic search examples (e.g. "이 데이터에서 …를 찾아줘"), aggregate `["전체 몇 개야?", "가장 큰 값은?", "평균은 얼마야?"]`.
- [ ] **Step 4:** Run → PASS; ruff clean.
- [ ] **Step 5:** Commit `feat(templates): add slot models, validation, and deterministic defaults`.

### Task 3: Fill skeletons, renderer, index writer

**Files:**
- Create: `templates/obot_rag/fill/{config.json.j2,chunking.json.j2,prompt.md.j2,routing.json.j2,bot.md.j2}`
- Modify: `app/templating.py`
- Test: `tests/test_templating_render.py`

**Interfaces:**
- Consumes: Task 1 chunker, Task 2 models + `assign_ids` + `KEY_LIKE`.
- Produces:
  - `fixed_files() -> dict[str, bytes]` keys `obot_rag/<relpath>` (skip `__pycache__`, `*.pyc`).
  - `render_document(doc_slug: str, filename: str, slots: DocSlots, obot_base_url: str) -> dict[str, str]` keys `obot_rag/data/{doc_slug}/{config.json,chunking.json,prompt.md,routing.json}`. `config.json` = config slots + `slug`, `document`, `obot_template_version`, `config_source`, `obot_base_url`.
  - `build_index_files(doc_slug: str, records: list[dict], slots: DocSlots, mode: Literal["obot","user"], model: str | None, vectors: np.ndarray | None, shard_bytes: int = 45 * 1024 * 1024) -> dict[str, bytes]` — calls `assign_ids`, `chunk_records`; `vectors` required iff `mode == "obot"`, shape `(len(chunks), dim)`, normalized + cast to float16 here. Manifest: `obot_template_version`, `slug`, `embedding_mode`, `embedding_model` (null in user), `dim` (null in user), `normalized: true`, `content_hash` = sha256 hex of `chunks.jsonl` bytes, `chunk_count`, `shards: [{"file","rows","sha256"}]`.
  - `chunk_records(records: list[dict], slots: DocSlots) -> list[dict]` (wraps fixed chunker with `slots.chunking`/`slots.config` dumps; records must already have `_id`).
  - `render_bot(bot_slug: str, doc_slugs: list[str], tone: str, language: str, system_prompt: str) -> dict[str, str]` key `obot_rag/bots/{bot_slug}.md`; content `"---\nslug: {slug}\ndocuments: a, b\ntone: …\nlanguage: …\n---\n{system_prompt}\n"`.
  - Jinja env: `StrictUndefined`, `autoescape=False`, `keep_trailing_newline=True`.

- [ ] **Step 1: Write failing tests:**
  - `test_fixed_files_verbatim`: every value equals the file bytes on disk; includes `obot_rag/__init__.py` and `obot_rag/chunker.py`; no `.pyc`.
  - `test_render_document_json_safe`: slot strings containing `"`, `\n`, `}}`, Korean → `json.loads` of config/chunking/routing round-trips exact values; `config["obot_template_version"] == TEMPLATE_VERSION`.
  - `test_prompt_md_contains_rules_and_slots`: contains each `answer_rules` item and the fixed rule lines; no `{{`.
  - `test_index_obot_mode`: 3 records, dim 4 vectors → shard loads with `np.load(BytesIO, allow_pickle=False)`, dtype float16, row norms ≈ 1 (atol 1e-2), manifest sha256 matches, `content_hash == sha256(chunks.jsonl)`.
  - `test_index_shards_split`: `shard_bytes` small enough to force 3 shards; rows sum to `chunk_count`; each file ≤ `shard_bytes`.
  - `test_index_user_mode`: no `.npy`, `shards == []`, `dim is None`, `embedding_model is None`.
  - `test_index_vectors_rejected_in_user_mode_and_required_in_obot` → `ValueError`.
  - `test_render_bot_header`.
  - `test_no_key_values_rendered`: render with defaults; no rendered text file matches `KEY_LIKE`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement. Shard rows per file = `max(1, (shard_bytes - 128) // (dim * 2))` (128-byte `.npy` header allowance); write with `np.save(BytesIO, arr, allow_pickle=False)`. JSONL lines with `json.dumps(..., ensure_ascii=False)`.
- [ ] **Step 4:** Run → PASS; ruff clean.
- [ ] **Step 5:** Commit `feat(templates): add fill skeletons, renderer, and index writer`.

### Task 4: Runtime loading — loader, embed client, store

**Files:**
- Create: `templates/obot_rag/fixed/{loader.py,embed_client.py,store.py}`
- Create: `tests/obot_runtime/obot_pkg.py` (test helper: build a package into `tmp_path` using Task 3 + fake vectors; purge `obot_rag*` from `sys.modules`, prepend `tmp_path` to `sys.path`, set transports, import)
- Test: `tests/obot_runtime/test_store.py`

**Interfaces:**
- Consumes: Task 3 renderer (helper only).
- Produces (all in package `obot_rag`, relative imports):
  - `embed_client.TRANSPORT: httpx.BaseTransport | None = None` (tests set it); `embed_client.make_client(timeout: float = 30.0) -> httpx.Client`.
  - `embed_client.EmbeddingError(Exception)`; `embed_client.embed(texts: list[str], mode: str, config: dict, manifest: dict, query: bool = False) -> np.ndarray` (float32, L2-normalized). obot: base `OBOT_EMBED_BASE_URL` or `config["obot_base_url"] + "/embed/v1"`, key `OBOT_EMBED_KEY`, model `manifest["embedding_model"]`, prefix when `query=True`. user: `EMBED_BASE_URL`, `EMBED_API_KEY`, `EMBED_MODEL`. Missing key → `EmbeddingError("… not set")`. `embedding_key_set(mode: str) -> bool`.
  - `loader.Doc` dataclass: `slug, config, chunking, prompt, routing, manifest, records: list[dict], chunks: list[dict]`; `loader.Bot`: `slug, documents: list[str], tone, language, system_prompt`; `loader.load_docs(base: Path) -> dict[str, Doc]`; `loader.load_bots(base: Path) -> dict[str, Bot]`; `loader.TEMPLATE_MAJOR = 1`; major mismatch or bad files → `loader.IndexLoadError`.
  - `store.Index` per doc: `matrix: np.ndarray | None` (float32), `ready: threading.Event`, `error: str | None`; `store.open_index(doc: Doc) -> Index` — obot: verify each shard sha256, dim == manifest dim, total rows == chunk_count, else `IndexLoadError` naming the file; user: cache path `Path(os.getenv("OBOT_CACHE_DIR", ".obot_cache")) / slug / f"{content_hash}-{safe_model}.f16.npy"` (`safe_model` = `re.sub(r"[^A-Za-z0-9._-]", "_", EMBED_MODEL)`); valid cache (rows == chunk_count) → ready; else background `threading.Thread(daemon=True)` embeds in batches of 64, writes via tmp file + `os.replace`, sets ready; failure stores `error`; `store.ensure_building(index: Index, doc: Doc) -> None` restarts it when not ready and no thread is running.

- [ ] **Step 1: Write failing tests:**
  - `test_loads_docs_and_bots`.
  - `test_obot_checksum_mismatch_raises`: flip a byte in a shard → `IndexLoadError` mentioning `embeddings-000.f16.npy`.
  - `test_obot_dim_or_count_mismatch_raises`.
  - `test_template_major_mismatch_raises`.
  - `test_user_mode_builds_cache_then_reuses`: MockTransport counting calls; first open → `ready.wait(5)`, cache file exists, rows == chunk_count; second open (fresh import) → ready immediately, 0 embedding calls.
  - `test_user_mode_failure_then_retry`: transport 500 → `error` set, key value absent from `error`; transport fixed → `ensure_building` → ready.
  - `test_query_prefix_obot_only`: captured request input `"Instruct: <task>\nQuery:질문"` in obot, raw in user; `Authorization: Bearer <env key>`.
  - `test_missing_key_raises_without_value`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement. Request body `{"model": m, "input": texts}`; response `data[i].embedding` ordered by `index`.
- [ ] **Step 4:** Run → PASS; ruff clean.
- [ ] **Step 5:** Commit `feat(templates): add runtime loader, embedding client, and numpy index store`.

### Task 5: Retrieval, LLM adapters, generator

**Files:**
- Create: `templates/obot_rag/fixed/{retriever.py,generator.py}`, `templates/obot_rag/fixed/llm/{__init__.py,anthropic.py,openai.py,obot.py}`
- Test: `tests/obot_runtime/test_retrieval.py`

**Interfaces:**
- Consumes: Task 4 `Doc`, `Index`, `embed`, `make_client`.
- Produces:
  - `retriever.tokenize(text: str) -> list[str]` — lowercase `\w+` tokens + for tokens containing Hangul, each adjacent char bigram.
  - `retriever.BM25(texts: list[str])` with `.scores(query: str) -> np.ndarray` (k1 1.5, b 0.75, idf `log(1 + (N - df + .5)/(df + .5))`).
  - `retriever.Hit(doc_slug: str, chunk_i: int, record_id: str, score: float, rrf: float)`.
  - `retriever.search(docs: list[tuple[Doc, Index, BM25]], question: str, top_k: int) -> list[Hit]` — one query embedding per distinct `(mode, query_task)`; per doc cosine and BM25 lists of `top_k*4`; RRF k 60 over all lists keyed by `(doc_slug, chunk_i)`; `score` = cosine (0.0 if absent).
  - `llm.LLMError`, `llm.LLMClient` protocol `chat(system: str, messages: list[dict], json_mode: bool = False) -> str`, `llm.provider_name() -> str | None` (`"claude"|"openai"|"obot"`), `llm.create(config: dict) -> LLMClient` (raises `LLMError("no answer LLM key set")`), `llm.strip_code_fence(text) -> str` (port).
  - Adapters: Anthropic `POST https://api.anthropic.com/v1/messages` headers `x-api-key`, `anthropic-version: 2023-06-01`, `max_tokens 2048`; OpenAI `POST https://api.openai.com/v1/chat/completions` (`response_format: {"type":"json_object"}` in json mode); OBot same shape at `config["obot_base_url"] + "/llm/v1/chat/completions"` with `OBOT_LLM_KEY`. Models: `OBOT_LLM_MODEL` or `claude-sonnet-5-5` / `gpt-5-mini` / `gemma-4-26b-a4b-it`. All use `embed_client.make_client(60.0)`. Errors → `LLMError` with provider + status code only.
  - `generator.answer(llm, system: str, question: str, hits: list[Hit], docs: dict[str, Doc], history: list[dict]) -> str`; `generator.sql_answer(llm, system, question, sql: str, rows: list[dict], history) -> str` (port, `HISTORY_LIMIT = 10`; context block per hit `[document: x | id: y]` + chunk text + `display_fields` values).

- [ ] **Step 1: Write failing tests:**
  - `test_bm25_korean_without_spaces`: chunk `"무선이어폰 노이즈캔슬링"` ranks first for `"이어폰 추천"` among 3 chunks.
  - `test_rrf_fuses_and_reports_cosine`: hand-built index where cosine and BM25 disagree → fused order matches computed RRF; score equals cosine.
  - `test_search_across_two_docs_returns_both`.
  - `test_llm_pick_order`: only `OBOT_LLM_KEY` → obot; all three → claude; none → `LLMError`.
  - `test_adapter_requests`: MockTransport asserts URL, headers, model override via `OBOT_LLM_MODEL`; anthropic json mode appends JSON instruction; error 500 → `LLMError` text without the key.
  - `test_history_truncated_to_10`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run → PASS; ruff clean.
- [ ] **Step 5:** Commit `feat(templates): add hybrid retriever, http llm adapters, and answer generator`.

### Task 6: Query router + SQL agent

**Files:**
- Create: `templates/obot_rag/fixed/{query_router.py,sql_agent.py}`
- Test: `tests/obot_runtime/test_sql.py`

**Interfaces:**
- Consumes: Task 4 `Doc`, Task 5 `llm`.
- Produces:
  - `query_router.route(llm, question: str, docs: list[Doc]) -> Literal["search","aggregate"]` — few-shots from every doc's `routing.json`; `LLMError`/bad JSON/other value → `"search"`.
  - `sql_agent.SQLError`, `sql_agent.MAX_ROWS = 100`, `sql_agent.Database(docs: list[Doc])` — one in-memory connection (`check_same_thread=False`, `threading.Lock`), table per doc named `doc.slug`, columns `_id` + config field union (`id_field`, text, numeric, filter, display), numeric → REAL with numeric-string coercion (non-numeric → NULL), others TEXT (non-str → `json.dumps`); identifiers quoted with `"` doubled. After load: `PRAGMA query_only = ON`, then `set_authorizer` (SELECT, READ, FUNCTION only). `.run(sql: str) -> list[dict]` wraps `SELECT * FROM (\n{sql}\n) LIMIT 100`, `fetchmany(100)`; sqlite errors → `SQLError`. `.describe() -> str` (tables, columns with types, 3 sample rows each).
  - `sql_agent.query(llm, question: str, db: Database) -> tuple[str, list[dict]] | None` — port (one retry with the error, then `None`).

- [ ] **Step 1: Write failing tests:**
  - `test_denied_statements`: `DELETE FROM t`, `UPDATE …`, `PRAGMA table_info(t)`, `ATTACH ':memory:' AS x`, `SELECT 1; DROP TABLE t`, `CREATE TABLE z(a)` → `SQLError`; table still intact afterwards.
  - `test_row_cap`: 250 records → `len(run('SELECT * FROM "d"')) == 100`.
  - `test_csv_numeric_strings_aggregate`: `"12000"`, `"9000"`, `"n/a"` → `MAX` = 12000.0, `"n/a"` row NULL.
  - `test_odd_field_names`: `price.amount`, `상품 명`, `a"b` columns queryable.
  - `test_ragged_records_null`.
  - `test_bot_db_one_table_per_doc`: two docs → join query works.
  - `test_route_fallbacks`: fenced JSON → aggregate; prose → search; `LLMError` → search; `{"route":"x"}` → search.
  - `test_query_retry_then_none`: fake llm returns bad SQL twice → `None`; bad then good → rows.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run → PASS; ruff clean.
- [ ] **Step 5:** Commit `feat(templates): add llm query router and read-only sql agent`.

### Task 7: Router + end-to-end, spec note

**Files:**
- Create: `templates/obot_rag/fixed/router.py`
- Modify: `docs/spec.md` §12.0 (one row "Template runtime": index loads at router import; user mode embeds in background with 503 warming-up; bot aggregate = one SQLite table per document; manifest `content_hash` = sha256 of `chunks.jsonl`)
- Test: `tests/obot_runtime/test_e2e.py`

**Interfaces:**
- Consumes: Tasks 4–6.
- Produces: `router.router: APIRouter`; module import loads `loader.load_docs/load_bots` from `Path(__file__).parent / "data"` / `"bots"`, `store.open_index` per doc, BM25 per doc; `sql_agent.Database` per doc/bot built lazily and cached. Endpoints (sync `def`):
  - `POST /obot/rag/{doc_slug}/chat`, `POST /obot/bots/{bot_slug}/chat`: body `ChatRequest(message: str 1–4000, history: list[Turn] max 20, top_k: int | None 1–20)`, `Turn(role: Literal["user","assistant"], content: str)`; response `{"answer": str, "sources": [{"document": filename, "record_id": str, "score": float}]}` (aggregate answers: `sources: []`). Flow: route → aggregate → `sql_agent.query` → `sql_answer`; else search (`top_k` default = doc `default_top_k`, bot = max over its docs) → `answer`. System prompt = doc `prompt` or bot `system_prompt`.
  - Errors: unknown slug 404; index not ready 503 `"obot index is warming up"` (and `ensure_building`); missing LLM/embedding key 503; `LLMError`/`EmbeddingError` 502 `"answer LLM request failed"` / `"embedding request failed"`.
  - `GET /obot/health` → `{"status":"ok","embedding_key":bool,"llm":provider_name(),"rags":[...],"bots":[...]}`.

- [ ] **Step 1: Write failing tests** (package built by `tests/obot_runtime/obot_pkg.py`, mounted on `FastAPI()` via `TestClient`, fake embed + fake LLM transports):
  - `test_search_chat_returns_answer_and_sources` (`document` = filename, `record_id` present).
  - `test_aggregate_chat_uses_sql`: fake LLM routes aggregate and returns `{"sql": "SELECT MAX(\"price\") AS m FROM \"products\""}`; answer request contains the rows.
  - `test_sql_failure_falls_back_to_search`.
  - `test_bot_chat_two_docs`: system prompt from bot file; sources may span both docs.
  - `test_health` (exact shape; `llm` null with no key, `"claude"` with `ANTHROPIC_API_KEY`).
  - `test_unknown_slug_404`, `test_validation_422` (empty message, 21 history turns, `top_k` 0).
  - `test_user_mode_warming_up_503_then_ok`: blocking fake transport → 503, release → 200.
  - `test_llm_error_502_without_key`: response body has no key value.
  - `test_import_raises_on_obot_manifest_mismatch`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement router; add the spec §12.0 row.
- [ ] **Step 4:** Full suite `uv run pytest -q` → PASS; ruff clean; `bash scripts/verify.sh` passes.
- [ ] **Step 5:** Commit `feat(templates): add generated chat router with end-to-end tests`.

---

## Addendum (2026-12-11, user request): hardening + scale

User decisions: chat `message` and every history turn `content` ≤ **1000** chars; do items "1 (safety/cost)" and "2 (scale)".

### Task 8: Request limits + shared HTTP client

**Files:** Modify `templates/obot_rag/fixed/{router.py,embed_client.py,llm/__init__.py}`, `docs/spec.md` §12.0 "Template runtime" row, design doc router bullet. Test: `tests/obot_runtime/test_e2e.py`, `tests/obot_runtime/test_store.py`.

- `ChatRequest.message`: `Field(min_length=1, max_length=1000)`; `Turn.content`: `Field(min_length=1, max_length=1000)`. History stays ≤ 20 turns.
- `embed_client.make_client(timeout)` returns a **cached** `httpx.Client` per `(timeout, id(TRANSPORT))` created lazily under a `threading.Lock`; callers stop using `with make_client() as c:` (no per-request close). Changing `TRANSPORT` (tests) yields a new client.
- Spec §12.0 "Template runtime" row: append "chat `message` and each history `content` ≤ 1000 chars".
- Tests: `test_message_over_1000_is_422`, `test_history_content_over_1000_is_422`, exactly 1000 chars → 200; `test_http_client_reused` (two embed calls → same client object; new TRANSPORT → different client).
- Commit `fix(templates): cap chat messages at 1000 chars and reuse http clients`.

### Task 9: Python 3.10 smoke job for generated code

**Files:** Create `scripts/build_sample_obot_pkg.py` (server side, 3.12: writes a full `obot_rag/` package for 2 docs + 1 bot in obot mode with deterministic fake vectors, using `app.templating` only), `tests/obot_runtime/py310_smoke.py` (standalone, stdlib + numpy + httpx + fastapi only, **no** `app.`/`tests.` imports, no pytest): sets `embed_client.TRANSPORT` to an `httpx.MockTransport` faking `/embed/v1/embeddings` and an OpenAI-shaped `/llm/v1/chat/completions`, imports `obot_rag.router`, mounts it, uses `fastapi.testclient.TestClient` to assert: health 200, doc chat 200 with sources, bot chat 200, aggregate route → SQL → 200, message of 1001 chars → 422; plus `sql_agent.Database.run` denials (`DELETE`, `PRAGMA`, `ATTACH`, `SELECT 1) ; SELECT (1`, `zeroblob`) raise `SQLError`. Exits non-zero on failure, prints `py310 smoke OK`.
- Modify `.github/workflows/ci.yml`: new job `generated-py310` (name `py310`): checkout, setup-uv, `uv sync --locked`, `uv run python scripts/build_sample_obot_pkg.py "$RUNNER_TEMP/gen"`, then `uv run --no-project --python 3.10 --with numpy --with httpx --with fastapi python -I tests/obot_runtime/py310_smoke.py "$RUNNER_TEMP/gen"`.
- Also add both commands to `scripts/verify.sh` only if it already runs comparable checks; otherwise leave verify.sh alone.
- Verify locally with the same two commands (uv can fetch 3.10).
- Commit `ci(templates): run generated chatbot smoke test on python 3.10`.

### Task 10: BM25 inverted index, float16 matrix, benchmark

**Files:** Modify `templates/obot_rag/fixed/{retriever.py,store.py}`, `pyproject.toml` (pytest marker). Create `tests/obot_runtime/test_bench.py`.

- `BM25.__init__` builds postings: `dict[token, (np.ndarray[int32] chunk_ids, np.ndarray[float32] tf)]` plus `len`/`avg`/`idf`; drop the per-chunk `Counter` list after build. `scores(query)` touches only postings of query tokens: `out[ids] += idf * tf * (k1+1) / (tf + k1 * norm[ids])`. Same results as before (keep existing tests green; add `test_bm25_matches_reference` comparing to a tiny brute-force implementation inside the test on random texts).
- Store keeps `index.matrix` as **float16** (obot shards and user cache); retriever computes cosine in blocks of 8192 rows: `sims[i:j] = matrix[i:j].astype(np.float32) @ q`. Dim checks unchanged.
- `test_bench.py` marked `@pytest.mark.slow`; `pyproject.toml` registers `slow` and default `addopts = "-m 'not slow'"`. Bench: 50 000 chunks, dim 1024 random normalized float16 matrix + synthetic Korean/English texts; asserts BM25 build < 10 s, `scores` < 0.2 s, block cosine top-k < 0.5 s, `matrix.nbytes == 50_000*1024*2`; prints timings. Run it once locally with `uv run pytest -m slow -q -s tests/obot_runtime/test_bench.py` and paste timings into the report.
- Commit `perf(templates): inverted-index bm25 and float16 matrix with blocked cosine`.
