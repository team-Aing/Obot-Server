# Document Processing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Upload / replace / delete documents (#10, #19, #21): store the raw file, parse JSON/JSONL/CSV into flat records, analyse fields.

**Architecture:** `app/documents/` holds pure parsing (`parser.py`), field analysis (`schema.py`), disk storage (`storage.py`) and use cases (`service.py`); `app/routers/documents.py` stays thin. Small files parse inline; larger ones in FastAPI `BackgroundTasks` with a session factory dependency (same pattern as `webhook.get_db_factory`). A lifespan sweep re-queues documents left `processing`.

**Tech Stack:** FastAPI, async SQLAlchemy, Alembic, pytest. New dependency: `python-multipart` (FastAPI's own requirement for `UploadFile`).

**Spec:** `docs/superpowers/specs/2026-12-12-documents-pipeline-design.md` (Part 1 + Lifecycle rules + Integration check), `docs/spec.md` §5.3, F-05, F-09, §7.3, §8.4 step 1.

## Global Constraints

- Formats: `.json`, `.jsonl`, `.csv` only (case-insensitive) → else per-file `INVALID_FILE` "JSON·JSONL·CSV만 올릴 수 있어요".
- `MAX_UPLOAD_MB` server env, default `50`; checked while streaming, before the whole file is read.
- `STORAGE_DIR` server env, default `storage`; layout `{STORAGE_DIR}/{rag_id}/{doc_id}/source.{ext}`, `records.jsonl`, `schema.json`.
- Inline parse threshold: files ≤ `1_048_576` bytes; larger → `processing`.
- Error body for documents: `{"code": "...", "message": "<Korean>"}`; never echo file contents beyond a line/item number.
- Every write: `require_csrf`, `get_owned_rag` (404 for others), `keys.lock_rag`.
- Tests fake nothing external here; they use the in-memory SQLite fixtures in `tests/conftest.py` and `tmp_path` for `STORAGE_DIR`.

## Review Focus

1. CSV saved by Excel (cp949) with Korean headers → parses, no `INVALID_FILE` (Task 1).
2. JSON with a top-level object holding two arrays, or a scalar → `INVALID_FILE` with a clear message (Task 1).
3. A 0-record file (`[]`, header-only CSV, blank JSONL) → `INVALID_FILE` "레코드가 없어요" (Task 1).
4. Two uploads named `products.csv` in one RAG → slugs `products`, `products-2` (Task 4).
5. Server restart mid-parse → document finishes on the next start instead of staying `processing` forever (Task 4).

---

### Task 1: Parser

**Files:**
- Create: `app/documents/__init__.py` (empty), `app/documents/parser.py`
- Test: `tests/test_documents_parser.py`

**Interfaces:**
- Produces: `FORMATS = ("json", "jsonl", "csv")`; `detect_format(filename: str) -> str | None`;
  `class ParseError(Exception)` with `.code: str = "INVALID_FILE"` and `.message: str` (Korean);
  `flatten(obj: dict) -> dict`; `parse_file(path: Path, fmt: str, on_progress: Callable[[int], None] | None = None) -> list[dict]` (progress 0–100).

Port `lkw-k/Obot` `src/obot/core/loader.py` (fetch with `gh api repos/lkw-k/Obot/contents/src/obot/core/loader.py --jq .content | base64 -d`) with these changes: JSON non-object item → `ParseError` naming the item index; JSONL invalid or non-object line → `ParseError` naming the line number; decoding UTF-8-sig then cp949 for all three formats; CSV rows with extra cells → `ParseError` with line number; zero records → `ParseError("레코드가 없어요")`. Keep per-column CSV numeric conversion (leading-zero codes stay strings), dot-key flattening, arrays as JSON strings.

- [ ] **Step 1: Write the failing tests**

```python
def test_json_array_and_single_array_object(tmp_path): ...  # [{"a":{"b":1}}] → [{"a.b":1}]; {"items":[...]} same
def test_json_two_arrays_or_scalar_is_invalid(tmp_path): ... # ParseError, .code == "INVALID_FILE"
def test_json_non_object_item_names_index(tmp_path): ...    # [{"a":1}, 3] → "2번째" in message
def test_jsonl_blank_lines_ok_bad_line_names_line(tmp_path): ...  # line 3 invalid → "3번째 줄" in message
def test_csv_utf8_bom_and_cp949(tmp_path): ...              # "이름,가격\n사과,1000".encode("cp949") → [{"이름":"사과","가격":1000}]
def test_csv_codes_keep_leading_zero(tmp_path): ...         # "zip\n01234\n" → "01234"
def test_csv_extra_cells_invalid(tmp_path): ...
def test_empty_files_invalid(tmp_path): ...                 # "[]", "a,b\n", "\n\n" → ParseError "레코드가 없어요"
def test_arrays_kept_as_json_strings(): ...                 # flatten({"t":[1,"가"]}) == {"t": '[1, "가"]'}
def test_detect_format(): ...                               # "A.CSV" → "csv", "notes.txt" → None
def test_progress_reaches_100(tmp_path): ...
```

- [ ] **Step 2:** `uv run pytest tests/test_documents_parser.py -q` → FAIL (module missing)
- [ ] **Step 3:** implement `app/documents/parser.py`
- [ ] **Step 4:** same command → PASS; `uv run ruff check app tests`
- [ ] **Step 5:** `git commit -m "feat(documents): parse json, jsonl and csv into flat records"` (also add one line to `docs/spec.md` §8.4 CSV bullet: "UTF-8 (BOM tolerated), then cp949")

### Task 2: Field analysis

**Files:** Create `app/documents/schema.py`; Test `tests/test_documents_schema.py`

**Interfaces:**
- Produces: `class FieldStat(BaseModel)`: `name: str`, `type: Literal["id","number","date","category","text"]`, `null_rate: float` (0–1, 3 decimals), `distinct: int`;
  `class DocSchema(BaseModel)`: `records: int`, `fields: list[FieldStat]` (first-seen order); `analyze(records: list[dict]) -> DocSchema`.

Port the rule classification from `lkw-k/Obot` `src/obot/core/schema.py` (`_classify`, `_pick_id_field`, date/category rules and constants); drop LLM refinement and `FALLBACK_ID_FIELD`. `distinct` counts `str(v)` of non-null values (exact; files are ≤50 MB).

- [ ] **Step 1: failing tests** — `test_types` (id/number/date/category/text on a 30-record fixture), `test_null_rate_and_distinct` (`[{"a":1},{"a":None},{"b":2}]` → a: null_rate 0.667, distinct 1), `test_field_order_first_seen`, `test_user__id_is_id` (`_id` unique strings → type `id`).
- [ ] **Step 2:** run → FAIL. **Step 3:** implement. **Step 4:** run → PASS.
- [ ] **Step 5:** `git commit -m "feat(documents): analyse field types, null rate and distinct counts"`

### Task 3: Storage + settings

**Files:** Create `app/documents/storage.py`; Modify `app/config.py` (+`storage_dir: Path` from `STORAGE_DIR`, `max_upload_mb: int` from `MAX_UPLOAD_MB`), `.env.example` (+2 names), `pyproject.toml`/`uv.lock` (`uv add python-multipart`); Test `tests/test_documents_storage.py`

**Interfaces:**
- Produces: `class FileTooLarge(Exception)`; `doc_dir(rag_id: str, doc_id: str) -> Path`;
  `async save_upload(upload: UploadFile, dest: Path, max_bytes: int) -> tuple[str, int]` (sha256 hex, size; streams 1 MiB chunks; on overflow deletes `dest` and raises `FileTooLarge`);
  `write_parsed(directory: Path, records: list[dict], schema: DocSchema) -> None` (atomic: tmp + `os.replace`);
  `read_records(directory: Path) -> list[dict]`; `read_schema(directory: Path) -> DocSchema`; `remove_doc(rag_id: str, doc_id: str) -> None` (missing dir OK).

- [ ] **Step 1: failing tests** — `test_save_upload_hash_and_size`, `test_save_upload_over_limit_removes_partial` (limit 10 bytes, 11-byte upload → `FileTooLarge`, file gone), `test_write_then_read_roundtrip` (Korean text intact), `test_remove_doc_missing_ok`. Use `monkeypatch.setenv("STORAGE_DIR", str(tmp_path))` + `get_settings.cache_clear()`.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** `git commit -m "feat(documents): store uploads on disk with a streaming size limit"`

### Task 4: Upload endpoint + background parse + startup sweep

**Files:** Create `app/documents/service.py`, `app/routers/documents.py`; Modify `app/main.py` (include router; lifespan calls `service.resume_processing(get_sessionmaker())` when `DATABASE_URL` is set); Test `tests/test_documents_api.py`

**Interfaces:**
- Consumes: Tasks 1–3; `app.slugs.slugify`, `next_free`; `app.keys.lock_rag`; `app.auth.current_user`, `get_owned_rag`, `require_csrf`.
- Produces:
  `get_db_factory() -> async_sessionmaker[AsyncSession]` (dependency in `service.py`, overridden in tests);
  `async parse_document(factory, doc_id: str) -> None` (parse in `asyncio.to_thread`, progress writes throttled to every ≥5 points, sets `ok`/`error`);
  `async resume_processing(factory) -> None`;
  `async add_documents(db, rag, files: list[UploadFile], names: list[str] | None) -> tuple[list[dict], list[str]]` (results in §7.3 shape, doc_ids to parse in background);
  `async ensure_no_pr_creating(db, rag) -> None` (409 `CONFLICT` "PR을 만드는 중이에요");
  `async mark_doc_written(db, rag, doc) -> None` (RAG shipped → `doc.changed = True`; RAG `merged` → `changes_pending`; remove `doc.doc_id` from the RAG's `open` PR `doc_ids`).
  Route `POST /rags/{rag_id}/documents` → `200 {"documents": [...]}`.

Result item fields exactly as §7.3: ok → `doc_id,name,slug,filename,format,records,fields(count),status`; processing → `+progress`; error → `doc_id:null` (or the id if the row exists), `filename,status:"error",error{code,message}`. "Shipped" = the RAG has any `PullRequest` with status `open` or `merged`.

- [ ] **Step 1: failing tests**

```python
async def test_upload_small_ok(user_client, rag): ...   # one csv → status ok, records/fields, slug "products"
async def test_upload_mixed_partial_200(...): ...        # [products.csv, notes.txt] → 200, second INVALID_FILE doc_id None
async def test_upload_duplicate_slug_suffix(...): ...    # products.csv twice → products, products-2
async def test_upload_korean_filename_slug(...): ...     # 상품목록.csv → sangpummongnok
async def test_upload_too_large_is_per_file(...): ...    # MAX_UPLOAD_MB tiny → FILE_TOO_LARGE in 200
async def test_upload_large_runs_in_background(...): ... # >1 MiB → processing, after request doc ok
async def test_upload_parse_error_sets_error(...): ...   # bad jsonl → status error, code INVALID_FILE
async def test_upload_other_users_rag_404(...): ...
async def test_upload_while_pr_creating_409(...): ...
async def test_upload_after_merge_marks_changes_pending(...): ...  # RAG merged → changes_pending, doc.changed
async def test_resume_processing_finishes_stuck_doc(...): ...
```

- [ ] **Step 2–4:** FAIL → implement → PASS (`uv run pytest tests/test_documents_api.py -q`).
- [ ] **Step 5:** `git commit -m "feat(documents): upload endpoint with background parsing"`

### Task 5: Replace + delete

**Files:** Modify `app/documents/service.py`, `app/routers/documents.py`, `app/models.py` (`Rag.deleted_slugs: Mapped[list[str]]` JSON, default `[]`), `app/routers/webhook.py` (on merge: `rag.deleted_slugs = []`, noted in PR); Create `migrations/versions/0005_rag_deleted_slugs.py` (check the latest revision id first); Test `tests/test_documents_api.py`, `tests/test_webhook.py` (+1 test)

**Interfaces:**
- Consumes: Task 4 (`ensure_no_pr_creating`, `mark_doc_written`, `parse_document`).
- Produces: `PUT /rags/{rag_id}/documents/{doc_id}` (single `file`; 413 `FILE_TOO_LARGE` over limit; keeps name/slug; new hash; re-parse; `200 {"doc_id","status","records"?}`);
  `DELETE /rags/{rag_id}/documents/{doc_id}` → 204; bots holding the doc lose it (`merged` → `modified`); a bot left with none → 409 `CONFLICT` with `bots: [{bot_id, name}]`; shipped doc → slug appended to `rag.deleted_slugs`; storage removed after commit.

- [ ] **Step 1: failing tests** — `test_replace_keeps_slug_and_marks_changed`, `test_replace_too_large_413`, `test_replace_wrong_type_422_invalid_file` (single-file → `ApiError(422, "INVALID_FILE")`), `test_delete_204_removes_files`, `test_delete_bot_loses_doc_becomes_modified`, `test_delete_last_doc_of_bot_409_lists_bot`, `test_delete_shipped_records_slug`, `test_webhook_merge_clears_deleted_slugs`, `test_migration_upgrade_downgrade` (follow `tests/test_migrations.py` pattern).
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** `git commit -m "feat(documents): replace and delete documents"`; update `docs/spec.md` §5.3 (never-shipped documents auto-renamed after merge) and F-05 (per-file `FILE_TOO_LARGE` in multi-upload, 413 on PUT) in a `docs(spec)` commit.

### Task 6: Finish

- [ ] `uv run pytest -q && uv run ruff check . && uv run ruff format --check .` → all pass
- [ ] Self-review the branch diff against Review Focus and the no-spaghetti rule; then `push` → `pr` skills (one `code-reviewer` run; PR body lists shared-file touches: `app/config.py`, `app/main.py`, `app/models.py`, `app/routers/webhook.py`, `pyproject.toml`, `.env.example`, `docs/spec.md`).
