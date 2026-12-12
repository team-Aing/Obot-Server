# Document processing + generation pipeline — design

Date: 2026-12-12 · Owner: Task 1 (이건우) · Spec: `docs/spec.md` §5, F-05, F-07, F-09, §7.3, §8.3–8.4, §9

## Intent

Close the gap between "the user uploaded files" and "a PR with a working chatbot is open in their repo".
Task 2 already serves the wizard screens, PR status (`GET /pull-requests/{id}`), the merge webhook, and
GitHub read access; the templates/renderer (`app/templating.py`) are merged. This work adds the two
missing Task 1 pieces so the product works end to end:

1. **Document processing** — upload / replace / delete documents, parse them into flat records, and
   analyse their fields (#10, #19, #21).
2. **Generation pipeline** — `POST /rags/{id}/pull-requests` (#15) and the background job that fills
   slots with Claude, builds the index, commits to the user's repo, and opens the PR (§8.4).

Two PRs, in this order (the pipeline consumes parsed documents):
`feat/t1-documents` → `feat/t1-pipeline`.

## Goals

- Every acceptance criterion of F-05 (documents part), F-07 (`POST …/pull-requests`), F-09 (add/replace/delete)
  and §8.4 has a test.
- Users can upload real-world files: Excel CSV exports (cp949), MongoDB JSON exports (`_id`), nested JSON.
- A PR job survives browser close, reports per-step progress, and a retry after failure reuses parsed
  records, Claude fills and the built index (no second Claude bill, no second embedding bill).
- No key value in any committed file, log or error (§10).

## Non-goals (later Task 1 work)

- The OBot embedding server itself (#33, Qwen3 on GPU), the OBot LLM proxy, per-key usage/limits.
- Key rotation (#23), bot prompt draft / edit (#25, #29).
- A job queue (Redis etc.), multi-process API servers.

## Anti-goals (would be a failure even if it "works")

- Claude writes code or touches fixed files (CLAUDE.md). Claude output only fills slots and is validated.
- Pushing to anything but the RAG's `obot/` head branch; non-idempotent edits to user files (§1, §9).
- Sending the full uploaded file to Claude (§8.3: schema + ≤20 sampled records only).
- Storing raw files or index artifacts in MySQL (§3).

## Constraints

- Stack fixed (§3): no new dependencies. Claude and the embedding server are called with `httpx`
  (already a dependency), not an SDK.
- One uvicorn process (`Dockerfile` CMD), MySQL 8, async SQLAlchemy.
- Task 2 modules (`app/github_client.py`, `app/github_port.py`, `app/routers/pull_requests.py`, `bots.py`,
  `webhook.py`, models) are not changed except where noted; any touch is listed in the PR.
- Every write to a RAG's documents/bots/target takes `keys.lock_rag` first (§14 handoff).
- Tests fake GitHub, Anthropic and the embedding server; no network (§11).

## Approaches considered (background work)

| | Approach | Trade-off |
|---|---|---|
| **A (picked)** | In-process background tasks: `asyncio` task per job, CPU work in `asyncio.to_thread`, all state in MySQL | No new infra; fits the single-process server. A restart interrupts running jobs → handled by a startup sweep (below) plus caches that make the retry cheap. |
| B | Redis queue + worker process | Survives restarts, scales out; but a new dependency and process (stack change needing approval), more moving parts than the MVP needs. |

The user picked **A** (2026-12-12).

## Decisions made with the user

- Approach A (above).
- CSV encoding: try UTF-8 (BOM tolerated) first, then **cp949** (Excel default in Korea). Spec §8.4 gets one line.
- Spec behaviour wins over the old `lkw-k/Obot` loader: an invalid JSONL line or a non-object JSON item makes the
  whole file `INVALID_FILE` (with the line/item number), instead of being skipped.
- User `_id` is the record id (already merged in `app/templating.py`).

## Part 1 — Document processing (`feat/t1-documents`)

### Files

| File | Role |
|---|---|
| `app/documents/parser.py` | `parse(path, fmt) -> list[dict]` + `ParseError(code, message)`. JSON / JSONL / CSV → flat records (nested → dot keys, arrays → JSON strings). Ported from `lkw-k/Obot` `loader.py` with the rule changes above; CSV numeric columns converted per column (no leading-zero codes like `007`). Progress callback by bytes/lines. |
| `app/documents/schema.py` | `analyze(records) -> DocSchema`: per field the inferred type (`number`/`date`/`category`/`text`/`id`), null rate, distinct-count estimate, plus `fields` (union, first-seen order). Ported from `schema.py` without the LLM refinement (the Claude fill replaces it). This is the §8.3 Claude input. |
| `app/documents/storage.py` | Files on disk under `STORAGE_DIR` (server env, default `storage/`, already git-ignored): `storage/{rag_id}/{doc_id}/source.{ext}`, `records.jsonl` (normalized), `schema.json`. Streams uploads to disk with a running byte count. Delete helpers. |
| `app/documents/service.py` | Use cases: add, replace, delete, background parse, startup sweep. Keeps the router thin. |
| `app/routers/documents.py` | `POST /rags/{id}/documents`, `PUT /rags/{id}/documents/{doc_id}`, `DELETE /rags/{id}/documents/{doc_id}`. (`PATCH` rename and `GET /rags/{id}` are Task 2's and exist.) |
| `app/config.py` | + `STORAGE_DIR`, `MAX_UPLOAD_MB` (default 50). Shared file → noted in the PR. |
| `tests/test_documents_parser.py`, `test_documents_schema.py`, `test_documents_api.py` | |

### Behaviour

- **Upload** (`files[]`, optional `names[]`): per file, in order:
  1. Extension not `.json/.jsonl/.csv` → result `status: error`, `INVALID_FILE`, `doc_id: null`; nothing stored.
  2. Stream to disk; over `MAX_UPLOAD_MB` → stop reading, delete the partial file, per-file `FILE_TOO_LARGE` (413 on `PUT`).
  3. Create the `Document` row: `slug = next_free(slugify(filename stem), slugs in this RAG)` (§5.3), `name = names[i]` or filename,
     `status: processing`, `progress: 0`, `content_hash` = SHA-256 of the raw bytes.
  4. Small files (≤ 1 MB, my call) parse inline and return `ok`/`error`; larger files return `processing` and parse in the background.
  - Always `200` with one result per file (partial failure allowed).
- **Parse job:** parse in a thread → write `records.jsonl` + `schema.json` → set `records`, `fields`, `status: ok`, `progress: 100`.
  Progress updates are throttled (every ~5 %). Failure → `status: error`, `error: {code, message}` (message in Korean, no file content beyond a line number).
- **Replace** (`PUT`, single `file`): same validation; keeps `doc_id`, `name`, `slug`; sets `changed = true`, new `content_hash`, re-parses.
  Response `{"doc_id","status","records"?}`.
- **Delete:** bots whose `doc_ids` contain the doc lose it and become `modified` (if they were `merged`); if any bot would be left with no
  documents → `409` listing those bots, nothing deleted. Otherwise delete the row and its storage folder → `204`.
- **Merged RAG:** add / replace / delete set RAG `status = changes_pending` (Task 2's `GET /rags/{id}` derives `pending_changes`).
- Every write: `require_csrf`, ownership via `get_owned_rag` (404 for others), `keys.lock_rag`.
- **Startup sweep:** documents left `processing` by a restart are re-queued (their source file is on disk).

## Part 2 — Generation pipeline (`feat/t1-pipeline`)

### Files

| File | Role |
|---|---|
| `app/pipeline/claude_fill.py` | `fill(doc_name, filename, schema, samples) -> DocSlots`. Anthropic Messages API over `httpx`, tool use with the `DocSlots` JSON schema. Samples (≤20, long values truncated) are wrapped as delimited data, never instructions. Validate with `validate_slots`; retry ≤2 times with the errors; then `default_slots` (`config_source: default`). API errors after retries → `LLM_ERROR`. Server env `ANTHROPIC_API_KEY` (OBot's own key), `OBOT_FILL_MODEL` (default `claude-sonnet-5-5`). |
| `app/pipeline/embed.py` | `embed_chunks(texts) -> np.ndarray` (float32, L2-normalized, 1024 dims) against the OBot embedding server (OpenAI-compatible `POST {OBOT_EMBED_SERVER_URL}/embeddings`, model `obot-embed-v1`), batched, retried on 5xx/timeout. `obot` mode only. Until #33 exists, tests use a fake server. |
| `app/pipeline/files.py` | Builds the full file set for a PR (§9): `fixed_files()`, `render_document`, `build_index_files`, `render_bot`, plus idempotent edits of user files (2 router lines when `auto_router`, `.env.example` names, `.gitattributes` `*.npy` lines in `obot` mode, `.gitignore` `.obot_cache/` in `user` mode, required packages in `pyproject.toml` / `requirements.txt`). Pure functions: input = current file text, output = new text or "unchanged". Change PRs include only affected `data/{slug}/` folders; deleted documents → folder removed. |
| `app/pipeline/github_write.py` | GitHub writes via the Git Data API: create head branch from base, one commit with all files (blobs → tree → commit → ref update), open PR, push a new commit to an open PR's branch. Uses an app-only installation token (see Lifecycle rules). |
| `app/pipeline/cache.py` | Per-document cache under `STORAGE_DIR/cache/{content_hash}/`: `fill-{template_version}.json`, index files (+ embedding model id). Reused on retry and for unchanged documents. |
| `app/pipeline/job.py` | Runs the 4 steps (§5.2) and writes `PullRequest.progress {step, done, total: 4}`, `files[]`, `doc_ids`, `bot_ids`, `status`, `number`, `url`, `error`. On failure: PR `failed` + `error {code, message}`, RAG `failed` (retryable). Startup sweep: PRs left `creating` → `failed` (`INTERRUPTED`). |
| `app/pipeline/service.py` | `enqueue_pr(rag_id, type, bot_id=None, head_branch=None, confirm_public=False) -> pr_id` — the §14 handoff to Task 2. All request validation lives here. |
| `app/routers/pull_requests.py` | + `POST /rags/{id}/pull-requests` (Task 2 file; one route added, noted in the PR). |
| `tests/test_pipeline_*.py` | Fake GitHub (records every write), fake Anthropic, fake embedding server. |

### `POST /rags/{id}/pull-requests` validation (spec F-07, §5.2)

- 400: no documents, no target, any document `processing`/`error`, public repo without `confirm_public`, `type: bot` before the
  RAG's first merge, `update` with nothing pending.
- 409: a PR for this RAG is `creating`; head branch exists on `create` → `BRANCH_EXISTS` + `suggested_branch`;
  (slug conflicts with the base branch never 409 for documents: never-shipped documents are auto-renamed, see Lifecycle rules).
- An `open` PR + `update`/`bot` → same `pr_id`, new commit on its branch (`open` → `creating` → `open`).
- 202 `{pr_id, status: "creating"}`; the job starts as a background task.
- Before the first merge, `draft` bots ride along in the `create` PR (F-12).

### Job steps

1. **organize_documents** — load each document's `records.jsonl` + `schema.json`; Claude fill per document (cache by
   `(content_hash, TEMPLATE_VERSION)`).
2. **build_index** — `prepare_index` → `obot` mode: embed chunks (cache) → `build_index_files`; `user` mode: no vectors.
3. **commit_branch** — build the file set; read the user files it edits from the base branch; one commit on the head branch.
4. **open_pr** — title + description: what was added, which `.env` keys to set (names only), documents with
   `config_source: default`, next steps. Store `number`, `url`, `files[]` (with `kind`), `mergeable`.

## Lifecycle rules (settled after the builder check)

User decisions (2026-12-12):
- **Slug conflict after the first merge:** a document that has never shipped in a PR is auto-renamed (`products` → `products-2`)
  and the `POST …/pull-requests` 202 response lists `slug_renames`; shipped slugs never change. Spec §5.3 sentence updated
  (replaces "409 SLUG_CONFLICT" for documents; bots keep the 409 rule).
- **Oversized file:** in the multi-file `POST` only that file gets a per-file `FILE_TOO_LARGE` error inside the 200; `PUT` returns 413.

My calls (builder may refine, not reverse):
- **Branches, never forced.** A retry of a failed job reuses its own head branch by committing on top of it (fast-forward).
  `BRANCH_EXISTS` only fires for a branch no PR row of this RAG owns. After a merge (or a closed PR), the next PR without an
  open one gets an auto-suffixed branch (`obot/x-2`, via `next_free` against existing branches) and returns it.
- **Pending work.** Adding a document to a RAG that has shipped a PR sets `changed = true` (never-shipped = changed).
  Deleting a shipped document records its slug in a new `rags.deleted_slugs` JSON column (Alembic migration, Task 1);
  the change PR removes those folders; the merge webhook clears the list (one-line addition to Task 2's `webhook.py`, noted in the PR).
  "Nothing pending" = no `changed` document, no `deleted_slugs`, no `draft`/`modified` bot.
- **No document writes while a PR is `creating`** → 409. While a PR is `open`, writes are allowed: the document is marked `changed`,
  the RAG keeps `pr_open`, and an `update` pushes a new commit to the open PR. The job reads every input file into memory in step 1.
- **Push to an open PR fails** → the PR row goes back to `open` with `error` set; RAG status unchanged. Only a never-opened PR becomes `failed`
  (RAG `failed`, retryable).
- **GitHub access in the job:** app-only. Resolve the repo's installation with the App JWT (`GET /repos/{owner}/{repo}/installation`),
  then an installation token. One public helper is added to Task 2's `app/github_client.py` (noted in the PR); all write calls live in
  Task 1's `app/pipeline/github_write.py`.
- **OBot embedding server auth:** internal server env `OBOT_EMBED_SERVER_URL` + optional `OBOT_EMBED_SERVER_KEY`; not the user's `obk_` key,
  no usage records. If `OBOT_EMBED_SERVER_URL` is unset, `POST …/pull-requests` for an `obot`-mode RAG returns 503 `EMBED_UNAVAILABLE`
  (new §7.1 code); `user` mode works end to end now.

## Integration check against Task 2 code (2026-12-12)

- **Merge webhook** (`app/routers/webhook.py`) finds the PR by `branch` + `status == "open"`, clears `changed` for `pr.doc_ids`,
  marks `pr.bot_ids` merged. So: the job sets RAG `pr_open` and PR `open` at `open_pr`; branch names stay unique per open PR.
  A document written while its PR is `open` is **removed from that PR's `doc_ids`** (it is re-added when an `update` pushes it),
  so a merge does not clear a change the PR does not carry.
- **`pending_changes`** in `GET /rags/{id}` counts only `changed` documents; deletions and bots are not counted there (display only;
  the "nothing pending" check above uses all three). Left as is.
- **Bots from Task 2's `POST /bots`** may have `tone`/`language` = null, an unchecked slug, or empty `doc_ids`, and `render_bot` rejects those.
  The PR request validates every bot it would ship: null tone → `friendly`, null language → `ko` (F-11 defaults, my call);
  an invalid slug or no documents → 400 `BOT_INVALID` listing the bots.
- `GET /pull-requests/{id}` returns `progress`, `files`, `mergeable`, `error` straight from the row, so the job writes those columns in the §7.3 shape.

## Left to the builder

- Exact module internals, helper names, batch sizes, progress throttling.
- How `pyproject.toml` / `requirements.txt` are edited minimally (text edit, not a re-serialise).
- The PR description wording (Korean).
