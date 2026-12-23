# OBot Server — Specification

> Source of truth for building **OBot Server**. Derived from the Notion pages
> "OBot 기능 명세서" (feature spec) and "OBot API 명세서" (API spec).
> If this file and the code disagree, this file wins. If this file is silent or
> marked **TBD**, stop and ask — do not invent behavior.

---

## 1. Product Overview

**OBot turns a user's documents into a RAG chatbot and delivers it as a Pull Request.**

1. A user signs in with GitHub on the OBot web app.
2. They upload documents (JSON / JSONL / CSV), pick an embedding mode, and pick a target repo/branch.
3. OBot generates the RAG setup (chunking, index, config, prompt, router code) from a fixed template and opens a PR in the user's repo.
4. The user merges, sets 1–2 keys in `.env`, deploys — and their service now exposes `/obot/...` chat endpoints.

Core principles:

- **Keys never go into PRs.** Only key *names* are written to `.env.example`.
- **Claude / GPT / Gemini keys never reach OBot.** With `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY`, answer generation runs inside the user's service with the user's own key. Choosing the OBot LLM (`OBOT_LLM_KEY`, §9.3) is the one opt-in case where questions and retrieved context are sent to OBot for generation.
- **Minimal footprint on user code.** The only edits to existing user files are 2 router lines in the FastAPI app file, dependency additions, missing key names in `.env.example`, the `*.npy` lines in `.gitattributes` (`obot` mode), and the `.obot_cache/` entry in `.gitignore` (`user` mode), all idempotent (§9). If no FastAPI app is found, the router file is not touched.
- **Outbound calls from the generated chatbot:** embedding (OBot or the user's endpoint) and the answer LLM the user configured (Claude, GPT, Gemini, or the OBot LLM). Nothing else.

### 1.1 System components

| Component | Responsibility | Repo |
|---|---|---|
| **OBot Web** | UI: login, RAG wizard, RAG/bot management, settings, admin | `team-Aing/Obot-client` |
| **OBot Server** (this repo) | Web API, GitHub OAuth + GitHub App integration, document parsing, RAG setup generation, PR creation, OBot embedding API, key management | `team-Aing/Obot-Server` |
| **Generated code** (`obot_rag/`) | Template code committed into the user's repo by PR; runs inside the user's FastAPI service | produced by this server |

### 1.2 Out of scope for OBot Server

- Running the user's chatbot. Chat endpoints (`/obot/rag/...`, `/obot/bots/...`, `/obot/health`) live in the **generated code**, but OBot Server owns the **template** that produces them (§9).
- Non-FastAPI target frameworks (future).

---

## 2. Glossary

| Term | Meaning |
|---|---|
| **Data / RAG** | A named collection of documents (e.g. "상품 안내"). One RAG = one PR target. Internal id `rag_*`. |
| **Document** | One uploaded file. **1 file = 1 document = 1 search unit.** Each document gets its own chat endpoint. Id `doc_*`. |
| **Record** | One item inside a document (a JSON object, a JSONL line, a CSV row). Records are the storage/retrieval unit. |
| **Bot** | A system prompt + a selected subset of documents from one RAG. Id `bot_*`. |
| **Embedding mode** | `obot` (OBot-hosted embedding, free, key issued per RAG) or `user` (user's own OpenAI-compatible embedding API, OBot never sees the key). |
| **OBot embed key** | Per-RAG key `obk_live_...` that authorizes calls to the OBot embedding API. Env var `OBOT_EMBED_KEY`. |
| **Answer LLM** | LLM used by the generated code to answer. One of Claude (`ANTHROPIC_API_KEY`), GPT (`OPENAI_API_KEY`), Gemini (`GEMINI_API_KEY`), OBot LLM (`OBOT_LLM_KEY`). |
| **Target** | Repo + base branch (receives the PR) + head branch (OBot creates it) + `auto_router` flag. |
| **Change PR** | A PR that syncs document add/replace/delete/rename to the repo (`type: update`). |
| **Bot PR** | A PR that only adds/updates bot prompt files (`type: bot`). |
| **slug** | URL/branch-safe identifier: lowercase ASCII letters, digits, hyphens. |

---

## 3. Tech Stack

> **Confirmed:** Python, FastAPI, MySQL. Other rows are proposed defaults.
> Agents must not swap any of these without approval.

| Area | Choice | Status |
|---|---|---|
| Language | Python 3.12 | ✅ confirmed |
| Web framework | FastAPI + Pydantic v2 | ✅ confirmed |
| DB | **MySQL 8**, SQLAlchemy 2.x (async, `asyncmy` driver), Alembic migrations | ✅ confirmed |
| Package manager | `uv` | proposed |
| Background jobs | Async job runner for PR creation and document parsing (e.g. `arq` + Redis). Jobs must survive the browser closing. | proposed |
| Templating | Jinja2 (template skeletons in §8.1) | proposed |
| GitHub | **One GitHub App** for both login (user authorization) and repo access (installation), via `httpx` | proposed |
| AI | Anthropic SDK, Claude Sonnet — fills template slots (§8) and drafts bot prompts. Uses **OBot's own** `ANTHROPIC_API_KEY` from the server `.env`, never the user's key. | proposed |
| Embedding | **Qwen3-Embedding-4B**, served as model id `obot-embed` behind an OpenAI-compatible API. Native dim 2560 → truncated to **1024** (MRL) and L2-normalized. Queries get the instruction prefix `Instruct: {query_task}\nQuery:{question}`; documents get no prefix. | ✅ confirmed (dim 1024 proposed) |
| OBot LLM | **gemma-4-26b-a4b-it**, served by an internal OpenAI-compatible server (llama.cpp `llama-server` on the school server; vLLM later) behind OBot's `POST /llm/v1/chat/completions`. Thinking mode off for chatbot answers. | ✅ confirmed |
| Tests | `pytest`, `pytest-asyncio`, `httpx.AsyncClient`; test DB is in-memory SQLite (`aiosqlite`), MySQL 8 only in CI for migrations (§16.1) | ✅ confirmed (2026-12-11) |
| Lint/format | `ruff` | proposed |
| Deploy | Docker, single server (SV) hosting web + embedding server; all production secrets in server `.env` | proposed |

**MySQL rules**
- Charset/collation: `utf8mb4` / `utf8mb4_0900_ai_ci` for every table (Korean names, emoji-safe).
- Structured fields (`target`, `doc_ids`, `progress`, `files`, `error`) use MySQL `JSON` columns.
- Uniqueness that is case-sensitive (slugs, branch names) uses a binary collation (`utf8mb4_bin`) on that column.
- Connections use `READ COMMITTED` isolation, so a read after taking a row lock (`SELECT … FOR UPDATE`) sees rows committed meanwhile, and no gap locks deadlock "check then insert". Invariants that must hold under concurrency are also enforced by the DB (e.g. one active key per RAG via a unique generated column).
- Large uploaded files and index artifacts are **not** stored in MySQL — store them on disk/object storage and keep only the path + content hash in the DB.

---

## 4. Users, Auth & Permissions

### 4.1 Roles

| Role | Access |
|---|---|
| Anonymous | Landing page, login endpoints, `GET /obot/health` (generated code) |
| `user` | Everything under their own account |
| `admin` | `user` + `/admin/*`. Granted by server env `ADMIN_GITHUB_LOGINS` (comma-separated) on GitHub login, and dropped on the next GitHub login once the name is removed from it; no API to grant admin. Admins act on other users' resources only through `/admin/*` (F-20). |
| OBot key holder | `POST /embed/v1/embeddings` only (Bearer `OBOT_EMBED_KEY`) |

### 4.2 Authentication

- **Login:** GitHub App **user authorization** (OAuth web flow of the same GitHub App). OBot reads only the user's id, login, name, and avatar at login. The user token cannot touch any repo until the user installs the App on that repo.
  - Why one App instead of a separate OAuth App: listing "installations this user can access" (`GET /user/installations`) works only with a GitHub App user token. With a separate OAuth App, OBot could not tell which installations belong to which user.
  - Store the user token encrypted (same scheme as embed keys) with its refresh token, and renew it with that refresh token shortly before it expires (GitHub user tokens last 8 hours, refresh tokens 6 months and one use each); use it only to list installations/repos. Use **installation tokens** for every write.
- **Repo access:** separate **GitHub App** installation; the user chooses which repos to grant. Permissions are the **minimum needed to open a PR** (confirmed):
  - `contents: write` — required to create the head branch and commit files (a PR cannot exist without a pushed branch). Also used to read the repo for FastAPI detection.
  - `pull_requests: write` — open PRs and receive `pull_request` webhook events (merged/closed sync).
  - `metadata: read` — mandatory read-only permission GitHub grants every App (repo name, branch list).
  - Nothing else. The server must only ever push to branches starting with `obot/` and must never push to the base branch. Wider permissions may be added later.
- **Session:** server-side session (stored in MySQL or Redis), delivered as an HttpOnly, Secure, `SameSite=Lax` cookie. `state` param required on OAuth.
- **Same-site deployment:** serve OBot Web and this API under the same site (e.g. `obot.example.com` + `/api` via reverse proxy) so the cookie works without `SameSite=None`.
- **CSRF:** every state-changing request (POST/PUT/PATCH/DELETE) must carry the header `X-OBot-CSRF` matching a token returned by `GET /users/me` (double-submit). Webhook, embedding, and LLM endpoints are exempt (they use signatures/keys), and so is `POST /guide/chat` (public, changes no state).
- **First login:** create the account, set `is_new=true`, redirect to `/welcome`. Returning users → `/`.
- **Account identities:** one OBot account holds a GitHub identity.
  - Calling the GitHub login endpoint **while signed in** links the identity to the current account instead of creating a new session (except from a suspended session, F-20).
  - Linking an identity that already belongs to another OBot account → `409 CONFLICT`. Accounts are never auto-merged.
- **Suspension (F-20):** every request of a suspended user that needs a signed-in user returns `403 ACCOUNT_SUSPENDED` with the reason in `message`. Login still works and sessions stay, so the web UI can show the reason and lifting the suspension restores access at once.

### 4.3 Ownership rule

Every RAG, document, bot, PR, and key belongs to exactly one user. Any access to another user's resource returns **404** (do not leak existence); the only exception is an admin using `/admin/*` (F-16, F-20). Writing to a repo the GitHub App cannot write to returns **403**.

---

## 5. Domain Model

### 5.1 Entities

```
User 1─* Rag 1─* Document
User 1─* Bot  *─1 Rag        (Bot.doc_ids ⊆ Rag.documents)
Rag  1─* PullRequest
Rag  1─0..1 ApiKey (active) ; ApiKey 1─* UsageRecord
User 1─* FailureLog
User 1─* GithubInstallation
User 1─1 UserSettings
```

| Entity | Key fields |
|---|---|
| **User** | `user_id`, `github_id?` (unique), `github_login?`, `name`, `avatar_url`, `role` (`user`/`admin`), `is_new`, `suspended_at?`, `suspended_reason?` (≤ 255), `created_at` |
| **Rag** | `rag_id`, `user_id`, `name` (Korean allowed, unique per user), `status`, `embedding_mode`, `embedding_provider?`, `embedding_model?`, `target {repo, base_branch, head_branch, auto_router}?`, `pending_changes` (derived), `created_at`, `updated_at` |
| **Document** | `doc_id`, `rag_id`, `name` (display), `slug` (immutable), `filename`, `format` (`json`/`jsonl`/`csv`), `records`, `fields`, `status`, `progress`, `changed` (replaced/renamed since last merged PR), `error?`, raw file storage ref |
| **Bot** | `bot_id`, `user_id`, `rag_id`, `name`, `slug`, `doc_ids[]`, `role`, `tone`, `language`, `system_prompt`, `status`, `pr_number?`, `updated_at` |
| **PullRequest** | `pr_id`, `rag_id`, `type` (`create`/`update`/`bot`), `bot_id?`, `status`, `number?`, `url?`, `branch`, `progress {step, done, total}`, `files[]`, `mergeable?`, `error?` |
| **ApiKey** | `key_id`, `rag_id`, `env_name` (`OBOT_EMBED_KEY`), `prefix`, encrypted key value, `created_at`, `last_used_at?`, `revoked_at?` |
| **UsageRecord** | `key_id`, date, `requests`, `tokens` |
| **ClaudeUsage** | date, `model`, `purpose` (`fill`/`prompt_draft`), `requests`, `input_tokens`, `output_tokens` — OBot's own Claude spend; token counts only, never prompt or response text |
| **GithubInstallation** | `installation_id`, `user_id`, `account`, `repo_count` |
| **UserSettings** | `default_embedding`, `default_llm`, `pr_branch`, `theme` |
| **FailureLog** | `failure_id`, `user_id` (deleted with the user), `rag_id?` (set to null when the RAG goes), `kind` (`upload`/`embedding`/`pull_request`), `target` (file or RAG name), `code`, `message`, `created_at` (F-20) |
| **AdminAction** | `action_id`, `admin_id?`, `admin_login`, `action` (`suspend`/`unsuspend`/`revoke_key`/`delete_bot`/`delete_rag`), `target_type`, `target_id`, `target_label`, `reason?`, `created_at`. Outlives its target and its admin: names are copied, the target has no foreign key (F-20) |

### 5.2 State machines

**RAG `status`:** `draft` → `pr_open` → `merged`; `merged` → `changes_pending` (documents changed after merge) → `pr_open` → `merged`; any → `failed` on PR failure (retryable). A RAG that was never merged goes back to `draft` instead, with the reason kept on the PR's `error`, so the user can retry, change the target, or delete it (decided 2026-12-12).

**PR `status`:** `creating` → `open` → `merged` | `closed`; `creating` → `failed`.
PR progress steps (in order, `total = 4`):
1. `organize_documents` — parse/normalize documents
2. `build_index` — build the search index
3. `commit_branch` — commit files to the head branch
4. `open_pr` — open the PR

**Document `status`:** `processing` (with `progress` 0–100) → `ok` | `error`.

**Bot `status`:** `draft` (new, waiting for PR) → `pr_open` → `merged`; `merged` → `modified` (edited, waiting for PR) → `pr_open` → `merged`.

**Embedding mode:** `obot` | `user`.

PR/bot/RAG statuses are kept in sync with GitHub through GitHub App webhooks (`pull_request` events, `POST /github/webhook`).
- **merged** → PR `merged`; RAG `merged` (or `changes_pending` if more changes are waiting); included bots still `pr_open` become `merged` (a bot edited after the push stays `modified`); clear `changed` flags on included documents.
- **closed without merge** → PR `closed`. The RAG goes back to `draft` if it was never merged, otherwise to `changes_pending`; included bots go back to `draft` / `modified`. Nothing is deleted on OBot.
- **One OBot PR per RAG at a time.** If this RAG already has an OBot PR in `creating` → 409. If it has one in `open`, a new `update` or `bot` request **pushes a new commit to that PR's branch** instead of opening another PR (same `pr_id`, status goes `open` → `creating` → `open`).
- **Bot PRs require a merged RAG.** Before the RAG's first merge, bots ride along with the RAG's PR (F-12); `type: bot` returns 400 until then.

### 5.3 Naming & slug rules

| Thing | Display name | Machine id |
|---|---|---|
| RAG | Korean allowed (e.g. `상품 안내`), unique per user → suffix `-2`, `-3`, … on duplicate (F-05) | Branch: `obot/{romanized-name}` (e.g. `obot/sangpum-annae`) |
| Document | Korean allowed, editable anytime | `slug` from the **first uploaded filename** (e.g. `products.csv` → `products`). **Never changes**, even on replace/rename. |
| Bot | Korean allowed | `slug` auto-suggested from name, user-editable (e.g. `쇼핑 도우미` → `shopping`) |

- Slug charset: `^[a-z0-9]+(-[a-z0-9]+)*$`. Normalize: strip extension, **romanize Korean** (same rule as branches, e.g. `상품목록.csv` → `sangpummongnok`), lowercase, non-alnum → `-`, collapse/trim hyphens. If still empty, fall back to `doc-{n}`.
- Romanization of Korean for branch names: Revised Romanization of Korean.
- **Slug source (confirmed):** document slug comes from the filename, not the document name. (The "add document" dialog copy should be updated to say the filename is used in the API URL.)
- **Slug uniqueness — per target repo.** All chat routes in one user service share one namespace, so two documents (even one from OBot and one already in the repo) in the same repo cannot both be `products`.
  - Within one RAG: on upload, a duplicate slug gets `-2`, `-3`, … automatically.
  - Against the repo: checked at `PUT /rags/{id}/target` and again at PR creation, against existing `obot_rag/data/*` and `obot_rag/bots/*` in the base branch, excluding this RAG's own documents and bots. (Only one RAG can target a repo, F-06, so no other OBot RAG shares the namespace.)
  - While a RAG has never been merged, conflicting slugs are auto-renamed (`products` → `products-2`) and the response lists the renames. After the first merge, shipped slugs never change; a **new** document (never in a PR) that conflicts on a later change PR is auto-renamed the same way and the PR response lists `slug_renames` (decided 2026-12-12).
  - Bot slugs follow the same rule (user-editable, so conflicts return 409 with a suggestion instead of auto-renaming).

---

## 6. Features

Each feature has an ID, MVP flag, and acceptance criteria (AC). Agents should implement and test against the AC.
MVP: ✅ = MVP, ⏳ = later, ❌ = not in MVP.

### F-01 Landing page ✅
Static content served by the web client. Server: no work beyond auth endpoints.

### F-02 Login — GitHub ✅
- AC1: `GET /auth/github/login` redirects to the GitHub App's user authorization page with a random `state` stored server-side.
- AC2: Callback with invalid/missing `state` or `code` → 400, no session.
- AC3: First login creates a User with `is_new=true` and redirects to `/welcome`; returning user redirects to `/` and `is_new` becomes `false`.
- AC4: Logout deletes the session (204). RAGs and bots remain.
- AC5: Login while signed in links the identity to the current account (except from a suspended session, F-20) and redirects back (`/` or the `next` URL). Identity already linked elsewhere → 409, nothing changes.

### F-03 Main & welcome ✅ (stats ⏳)
- Top menu: Home · My Data (RAGs) · Bots · Settings.
- Welcome checklist "3 steps to your first chatbot": create RAG → create bot → merge PR. Dismissable ("나중에 할게요").
- ⏳ `GET /dashboard/summary` (counts, onboarding flags, recent PRs).

### F-04 RAG wizard ① — embedding ✅
- `POST /rags` creates a `draft` RAG with the chosen mode. If `obot`, issue an OBot embed key immediately.
- `user` mode stores `provider` and `model` as free text only — **never** a key value. OBot does not maintain a provider list: the generated code calls any OpenAI-compatible embedding endpoint the user configures; anything else is the user's responsibility.
- `PUT /rags/{id}/embedding` changes the mode (draft only). Changing mode marks the index for rebuild; `obot → user` revokes the OBot key.
- Cancel at any step (1–4): `DELETE /rags/{id}` deletes the draft, its documents, and its key. Deleting a RAG that has shipped: §7.3.
- AC: user mode request body containing a key field is rejected with 400.

### F-05 RAG wizard ② — name & documents ✅
- `PATCH /rags/{id}` sets the RAG name; returns the saved `name` and `suggested_branch`. A name another RAG of the same user has gets a free suffix (`name-2`, `name-3`, …) instead of an error; 409 only when two requests race for it (decided 2026-12-22).
- `POST /rags/{id}/documents` (multipart `files[]`, optional `names[]`): one file = one document.
  - Accept **JSON, JSONL, CSV only**. Others → per-file `status: error`, `code: INVALID_FILE`.
  - Partial failure still returns **200** with per-document status.
  - Large files parse asynchronously: `status: processing` + `progress`; client polls `GET /rags/{id}`.
  - On success report `records` and `fields`.
- Wizard cannot proceed while any document is `processing` or `error` (enforced at PR creation: 400).
- File size limit: **50 MB per file** (configurable via server env `MAX_UPLOAD_MB`, may be raised later). All of one user's documents together (source files, every RAG) may hold at most **100 MB** (server env `MAX_USER_UPLOAD_MB`, decided 2026-12-12); a file that would pass it gets the same `FILE_TOO_LARGE` with a quota message (checked after the upload is copied, under the RAG lock). No separate record-count limit for now. Exceeding → `FILE_TOO_LARGE`, checked before the whole file is read: a per-file error inside the 200 for `POST …/documents`, `413` for the single-file `PUT` (decided 2026-12-12).
- Claude fills each document's template slots (field mapping, chunking, prompt) according to the document's type and shape (see §8).

### F-06 RAG wizard ③ — repo & branch ✅
- `GET /github/repos` lists repos accessible through the user's GitHub App installations: `full_name`, `default_branch`, `private`, `language`, `fastapi_app` (path or `null`), `pushed_at`, `recently_used`. Recently used first. Supports `page`, `q`. No repos → `repos: []` + `install_url`. No linked GitHub identity, or a stored GitHub user token that GitHub rejects (expired/revoked, 401) → `repos: []`, `github_connected: false`, `connect_url` (the client sends the user to log in again).
- FastAPI detection: find the file with an `app = FastAPI()` statement (e.g. `app/main.py`) that the router lines can follow: at module level first, else inside a function such as `create_app()`. `null` if there is none, the file is over 200,000 characters, or it is not valid Python 3.12 (also for `return FastAPI()`, which leaves no variable to edit).
- `GET /github/repos/{owner}/{repo}/branches` lists branches.
- `PUT /rags/{id}/target` saves `repo`, `base_branch`, `head_branch` (default `obot/{romanized-name}`), `auto_router`.
  - Draft only (else 400). The RAG needs a name first (F-05) unless `head_branch` is given. `head_branch` must match `obot/{slug}` and never equal `base_branch`; `base_branch` must be a valid git ref name and exist (else 400). The default branch slug is cut to 200 characters at a hyphen; if the name romanizes to nothing it falls back to `obot/{rag-id}`. A repo the GitHub App cannot reach is treated like no write permission (403).
  - If `fastapi_app` is `null`, force `auto_router=false` (PR contains only `obot_rag/` + dependencies; user adds the 2 lines manually).
  - No write permission → 403.
  - **One RAG per repo:** if any other OBot RAG (from any user) already targets this repo → `409 CONFLICT` (checked after the 403 write-permission check). If it is the user's own RAG, they add documents to it instead; a second OBot user in the same repo is not supported in MVP. The generated code reads a single `OBOT_EMBED_KEY` / `EMBED_*` set, so two RAGs in one repo cannot both work (§9.3). The error does not reveal the other RAG's owner or name. **Hold:** a RAG holds its repo from the moment its target is saved, in any status, keyed by the GitHub repo id (`rags.target_repo_id`, unique; survives renames and case changes). The hold is released by saving a different target (draft only), deleting the RAG (§7.3), or deleting the account. A merged RAG keeps its repo until it is deleted, on its own or with its last bot (F-13). The client also offers to delete the RAG when the user picks a repo their own RAG holds.
  - **Public repo warning:** the PR commits the user's normalized records (`records.jsonl`, `chunks.jsonl`) into the repo. If the target repo is public, the response includes `"public_repo": true` and the client must show "your documents will be public". PR creation then requires `"confirm_public": true` in the body (else 400).

### F-07 RAG wizard ④ — summary, env, PR ✅
- `GET /rags/{id}/summary` returns the summary and `env_text` for "copy all":
  - `obot` mode: `OBOT_EMBED_KEY=<full value>`.
  - `user` mode: `EMBED_BASE_URL=`, `EMBED_API_KEY=`, `EMBED_MODEL=<model from step ①>` (names only, except the model).
  - Answer LLM key **names only**: `ANTHROPIC_API_KEY=`, `OPENAI_API_KEY=`, `GEMINI_API_KEY=`, `OBOT_LLM_KEY=` (user fills one).
- `POST /rags/{id}/pull-requests` with `{"type":"create"}` → 202 `{pr_id, status:"creating"}`. Async; keeps running if the browser closes. ~30 s for small data; large documents in `obot` mode can take minutes (embedding), so there is no hard timeout — progress is reported per step.
  - 400 if no documents or no target. 409 if another PR for this RAG is in progress.
  - Head branch already exists → 409 `BRANCH_EXISTS` + `suggested_branch` (e.g. `obot/sangpum-annae-2`). Retry with `head_branch` in the body.
  - On failure, normalized documents and built index are **reused** on retry.
- `GET /pull-requests/{pr_id}` exposes progress (§5.2), and on completion: PR URL/number, changed files, `mergeable`.
- Completion screen offers "create a bot with this RAG".

### F-08 My RAGs — list ✅
- `GET /rags`: totals (`rag_count`, `document_count`) + per-RAG `document_count`, `embedding_mode`, `repo`, `status`, `pr_number`, `updated_at`.
- Empty state handled by client.

### F-09 My RAGs — document management ✅
- Add: `POST /rags/{id}/documents` (same rules as F-05).
- Replace: `PUT /rags/{id}/documents/{doc_id}` (multipart `file`). Name and slug are kept; document is marked `changed`.
- Rename: `PATCH /rags/{id}/documents/{doc_id}` (display only; slug kept).
- Delete: `DELETE /rags/{id}/documents/{doc_id}` → 204. Bots using the document lose it from `doc_ids` and become `modified`. If that would leave a bot with **no** documents → 409 listing those bots (the user must edit or delete them first).
- Any of the above on a merged RAG sets RAG `status = changes_pending` and increments `pending_changes`.
- "Send change PR": `POST /rags/{id}/pull-requests {"type":"update"}`. `.env` does not change.
- `GET /rags/{id}` lists documents with `endpoint: /obot/rag/{slug}/chat`.

### F-10 API key management ✅ (usage ⏳)
- `GET /rags/{id}/api-key` returns the full key for copying. Not `obot` mode → 404.
- `POST /rags/{id}/api-key/rotate`: issue new key, **revoke old key immediately**, return the full new key once in the response plus `revoked_key_prefix` (`null` if the RAG had no active key). Runs under the RAG lock; any RAG status. Not `obot` mode → 404.
- Two key kinds per RAG, each at most one active (decided 2026-12-15): `embed` (`obk_live_…`, `OBOT_EMBED_KEY`, issued automatically in `obot` embedding mode) and `llm` (`obk_llm_…`, `OBOT_LLM_KEY`, issued on request by `POST /rags/{id}/llm-key` in either embedding mode). A key only works on its own API (embed key on `/llm` → 401). `GET /rags/{id}/api-key` and `/rotate` take `?kind=embed|llm` (default `embed`); the `obot`-mode-only 404 applies to `embed` only. `env_text` fills `OBOT_LLM_KEY` when an LLM key is active.
- Keys are stored **encrypted (reversible)**, not hashed, so users can re-copy them (confirmed). Use authenticated encryption (e.g. Fernet/AES-GCM) with the master key in server env `OBOT_KEY_ENCRYPTION_KEY`. Also store a SHA-256 hash for fast lookup on verify.
- ⏳ `GET /rags/{id}/api-key/usage?from&to`.

### F-11 Bot builder ① — input ✅
- Inputs: name (Korean allowed), RAG, documents within that RAG, role (free text), tone (`friendly` | `polite` | `concise`), language (e.g. `ko`).
- If the user has no RAG, client shows "create RAG" — server returns empty lists normally.

### F-12 Bot builder ② — prompt draft & save ✅
- `POST /bots/prompt-draft`: Claude Sonnet turns the inputs into a system prompt (~10 s). "Regenerate" calls the same endpoint. Claude sees the bot inputs plus the chosen documents' names and field names, never their records. `doc_ids` outside the RAG → 400; unknown tone → 400; one draft in flight per user (else 429); Anthropic failure after one retry → 502 `LLM_ERROR`. The draft is capped at 4000 characters.
- `POST /bots` saves the bot with `status: draft`. Saved bots are included in the linked RAG's **next** PR.
- `doc_ids` must belong to `rag_id` → else 400.
- Bot values are checked on input (create, edit, draft), not first at PR time: `slug` matches `[a-z0-9]+(-[a-z0-9]+)*` (it becomes `obot_rag/bots/{slug}.md`), `language` is a language tag like `ko` or `en-US` (it goes into the front matter), and a `system_prompt` that looks like an API key is rejected (it is committed to the repo). Otherwise 400. `DELETE /bots/{id}` → 409 while the RAG's PR is `creating`.

### F-13 Bot list & edit ✅
- `GET /bots`: per bot — RAG name, document names, endpoint `/obot/bots/{slug}/chat`, status, `pr_number`, plus `pending_count` (bots not yet sent to the repo).
- `POST /bots`: non-admin users may own at most **3 bots** in total; a 4th creation → 409 `BOT_LIMIT`. Admins have no limit (decided 2026-12-22).
- `PATCH /bots/{id}` (partial: name, doc_ids, role, tone, language, system_prompt) → `status: modified`; a `draft` bot (never shipped) stays `draft`. Slug is fixed. `doc_ids` non-empty and in the bot's RAG, else 400; tone one of F-11, else 400; `system_prompt` ≤ 10,000 chars. 409 while the RAG's PR is `creating`.
- "Send PR": `POST /rags/{rag_id}/pull-requests {"type":"bot","bot_id":...}` — branch `obot/bot-{bot_slug}`, changes **only** the bot prompt file. `.env` unchanged.
- `DELETE /bots/{id}`: deletes from OBot only; code already in the repo remains. Deleting the **last** bot of a RAG deletes the RAG too (decided 2026-12-22): documents, cached vectors, PR records, usage and keys, so its name and repo are free again. The client must say so before the user confirms, and then sends `?with_data=true`; deleting the last bot without it → 409, so a stale page never deletes data unannounced. 409 while the RAG's PR is `creating`.

### F-14 Generated PR ✅
See §9 for the exact file set and rules.

### F-15 OBot embedding API ✅
- `POST /embed/v1/embeddings`, **OpenAI-compatible** request/response, so generated code can switch between OBot and user embeddings by changing only `base_url`.
- Auth: `Authorization: Bearer {OBOT_EMBED_KEY}`. Missing/invalid/revoked → 401. Over limit → 429.
- Usage (requests, tokens) aggregated per key per day.
- **Model ids are versioned and frozen.** `obot-embed` = Qwen3-Embedding-4B, 1024 dims, L2-normalized. The vectors behind an id must never change, because indexes committed in users' repos were built with it. A new model gets a new id (e.g. `obot-embed-2`). Old ids keep being served until no merged RAG uses them; moving a RAG to a new model happens through a change PR that re-embeds everything.
- Request limits: at most **32** inputs per request, each at most **4000** characters (decided 2026-12-13); `model` must be `obot-embed`. Otherwise `400 VALIDATION_ERROR`. Generated code sends one query at a time.
- Embedder busy (queued over 10 s behind other work) or `OBOT_EMBED_SERVER_URL` unset → `503 EMBED_UNAVAILABLE`; embedder failure → `502 EMBED_ERROR`.
- Rate limits per RAG, across all its keys so rotating does not reset them (requests/min, tokens/day), configured via server env (`OBOT_EMBED_RPM`, `OBOT_EMBED_TOKENS_PER_DAY`; empty or 0 = off). Values are set after testing, before release (§12.0); until then no limit is enforced.

### F-15a OBot LLM API ✅
- `POST /llm/v1/chat/completions`, **OpenAI-compatible**, called by generated code when `OBOT_LLM_KEY` is set (§9.3). Auth: `Authorization: Bearer {OBOT_LLM_KEY}` (an `llm`-kind key, F-10). Missing/invalid/revoked/wrong kind → 401.
- Request: `model` must be `gemma-4-26b-a4b-it`; 1–50 `messages` (`system` / `user` / `assistant`, string content), at most 20,000 characters in total (about 11k tokens of Korean; the model context is 16k); `max_tokens` is capped at 1024 (default 1024); optional `temperature` 0–2 and `response_format` `{"type":"json_object"}`. Other fields are ignored; no streaming. Otherwise `400 VALIDATION_ERROR`.
- OBot always turns thinking mode off and forwards with its own server key (`OBOT_LLM_SERVER_URL`, `OBOT_LLM_SERVER_KEY`). The reply has only `choices[].message.content`, `finish_reason`, and `usage`.
- Admission follows the model server (decided 2026-12-21): its 4 slots share one 16,384-token context, and requests that together overflow it all fail. OBot therefore admits requests first-come first-served while at most 4 are running **and** their estimated tokens (Hangul, Latin letters and spaces ÷ 1.5, every other character 1, plus 8 per message, plus the capped `max_tokens`; the server must run with a unified KV cache, `-c 16384 -np 4 --kv-unified`) fit in 16,384; one request larger than that runs alone. Queued over 10 s or `OBOT_LLM_SERVER_URL` unset → `503 LLM_UNAVAILABLE`; model failure or 60 s timeout (one attempt) → `502 LLM_ERROR`.
- Usage per key per day as in F-15. Limits per RAG across its `llm` keys (`OBOT_LLM_RPM`, `OBOT_LLM_TOKENS_PER_DAY`; empty or 0 = off). The daily token limit is soft: requests already in flight may pass it, and a request the client abandons mid-answer is not metered.

### F-16 Admin dashboard ✅
- `GET /admin/stats?period=7d|30d|all` (default `30d`): users, rags, documents, bots, pull_requests created in the period, and embedding_tokens used in it. Unknown period → 400.
- `GET /admin/recent?limit` (default 10, 1–50): newest RAGs (user, document count, mode) and bots (user, RAG name). `user` is the GitHub login, or the name when no login is set; a draft RAG's `name` may be `null`.
- `GET /admin/claude-usage?period=7d|30d|all` (default `30d`): OBot's own Claude calls (slot fill, prompt drafts) in the period — requests, input/output tokens and an **estimated** cost in USD, in total, per purpose and per day (oldest first, days with no calls left out). Also the current UTC month's estimated cost and the monthly budget (`OBOT_CLAUDE_MONTHLY_BUDGET_USD`, `null` when unset). Cost = tokens × the model's list price per million tokens (USD; Sonnet 5.5 $2 in / $10 out); a model with no known price counts 0 and is listed in `unpriced_models`. The real bill and the remaining credit are only in the Anthropic Console: the admin page says so next to the numbers. Unknown period → 400.
  - Every Messages API response OBot gets back is counted from its `usage` field, so a slot-fill validation retry counts as its own request; failed HTTP attempts carry no usage and add nothing. Recording never fails the Claude call: a DB error is logged and the call goes on.
- Non-admin → 403.

### F-20 Admin management ✅ (decided 2026-12-23)
Admin only, non-admin → 403. The F-16 dashboard stays as it is; these are added next to it.

- **Users:** list and search by GitHub login or name, with bot and RAG counts. An admin suspends a user with a required reason (1–255 characters) and can lift it.
  - While suspended: every signed-in request → `403 ACCOUNT_SUSPENDED` (§4.2), and the user's OBot embed and LLM keys → 401. Nothing is deleted or revoked, so lifting it restores the same keys, bots and RAGs unchanged.
  - A suspended user cannot link another GitHub identity (§4.2) → `403 ACCOUNT_SUSPENDED`. A login started from a suspended session is a plain login with GitHub's account picker, not a link: the chosen GitHub account decides, so another account signs in normally and the suspended one sees its reason again.
  - A bot that uses only the user's own keys keeps running: it never calls OBot.
  - An admin account cannot be suspended → 409.
- **Keys:** list and search every OBot key by prefix, user or RAG name, with its last use (`last_used_at`, written after the usage record and separately from it). Only the prefix is ever returned. Force revoke needs a reason, takes effect at once and cannot be undone; the user can issue a new key (F-10). Already revoked → 409.
- **Bots and RAGs:** list, search, delete. Deleting a user's last bot of a RAG deletes the RAG too and needs `?with_data=true`, else 409 (F-13); the action log then records both deletes. Deleting a RAG deletes its bots, documents, keys and stored files, also when it was shipped. While a PR job is building from the RAG → 409. Code already merged into the user's repo stays there.
- **Failure log:** rejected uploads and parse errors (`upload`), embedding server failures during a PR job (`embedding`), and every other PR job failure (`pull_request`).
  - Stores only the error `code` and the message the user saw: never a key, a token, document content or internal error text. When that message quotes the file (duplicate column or field names, which are data when a CSV has no header), the log keeps it without the quoted part.
  - Not logged: a request cut off by the route's body size or file count limit before the upload code runs (`PUT` over `MAX_UPLOAD_MB` + 1 MB, `POST` over 20 files), and a request that ends in 404 or 409.
  - Writing it never changes the outcome of the request or job that failed. Rows are deleted after 90 days.
  - Failures from before this feature are not back-filled.
- **Admin action log:** every suspend, unsuspend, revoke and delete is recorded in the same transaction as the action. Never edited or deleted. No screen yet (later).
- **Existing services keep working (release condition).** Short downtime of the embedding and LLM APIs is acceptable while this is built, but once it ships everything that existed before must work without the user doing anything:
  - Every key active before the change is still active and accepted, with the same value. Migrations only add nullable columns and new tables (`0012` also rebuilds the two log tables of `0011`, which nothing had written to); they never update or delete rows of `api_keys`, `users`, `rags`, `bots` or `documents`.
  - `OBOT_KEY_ENCRYPTION_KEY` and the vectors behind `obot-embed` (F-15) do not change.
  - Requests of users who are not suspended behave exactly as before. A failure to store `last_used_at` never fails a model API call that would have succeeded.
- ⏳ Later: action log screen, PR list with retry, server status, service settings (upload size, bots per user, pause sign-ups), notice banner, inbox, funnel and test-account filters.

### F-17 Deployment ✅
- Single server (SV), Docker. Web API + embedding server on the same host.
- All production secrets via server `.env` only. Never committed.
- API container (decided 2026-12-13): runs as a non-root user with **one** uvicorn worker (job limits, background tasks and the startup sweep are per process); uploads and caches live on the `storage` volume; the port is published on `127.0.0.1` only, behind the host's reverse proxy, whose `X-Forwarded-*` headers are trusted (`--proxy-headers`). When the proxy serves the API under a prefix (the web client uses `/api/v1`), set `UVICORN_ROOT_PATH` so OAuth redirect URIs carry it. The proxy must then **strip** that prefix before forwarding, pass the original `Host` header (nginx: `proxy_set_header Host $host`), and set `X-Forwarded-Proto`; otherwise every route 404s or redirect URIs point at the internal address. The code and the image stay root-owned; only `/app/storage` is writable by the app user.
- Layout (decided 2026-12-21): one `docker-compose.yml` runs `db` (MySQL 8, `127.0.0.1:3306`), `migrate` (`alembic upgrade head`, runs first), `api` (`127.0.0.1:${OBOT_API_PORT}`, default 8000), `web` (the Next.js client from `team-Aing/Obot-client`, built from `OBOT_CLIENT_DIR`, default `../Obot-client`, on `127.0.0.1:${OBOT_WEB_PORT}`, default 3000), and `proxy` (nginx on `OBOT_HTTP_PORT`, `deploy/nginx.conf.template`: `/api/v1/` → API with the prefix stripped, `/` → web). The model servers (obot-embed `:8081`, gemma `:8080`) already run natively on the host and bind `127.0.0.1`, so `api`, `web` and `proxy` use the host network. TLS is terminated in front of the proxy, and login needs HTTPS because the session cookie is `Secure`. The proxy therefore always sends `X-Forwarded-Proto: https` and sets `X-Forwarded-For` to the peer address, or, when the peer is the HTTPS relay (`OBOT_RELAY_IP`), to the visitor address the relay reports. It replaces any such headers from the client, because uvicorn trusts only the proxy (`--forwarded-allow-ips 127.0.0.1`). MySQL credentials for the `db` container live in `db.env`, which only `db` reads, so the API never holds the root password. The web client is built with `NEXT_PUBLIC_API_BASE_URL=/api/v1` and renders on the server through `API_INTERNAL_URL=http://127.0.0.1:${OBOT_API_PORT}`. The loopback ports are configurable (`OBOT_API_PORT`, `OBOT_WEB_PORT`) because the server is shared. Every container has a memory limit with no extra swap (`memswap_limit`), and on a small server `MAX_UPLOAD_MB` is lowered rather than the API limit raised, so OBot can never push the kernel into killing a model server. Deploy by hand with `bash scripts/deploy.sh`, which pulls both repos, builds, starts everything, and waits for `/api/v1/health`. Merges to `main` deploy on their own (§16.2).
- PR pipeline env: `ANTHROPIC_API_KEY` (OBot's own, slot fill), `OBOT_FILL_MODEL` (default `claude-sonnet-5-5`), `OBOT_EMBED_SERVER_URL` + optional `OBOT_EMBED_SERVER_KEY` (internal embedding server, OpenAI-compatible; not a user `obk_` key, no usage records), `OBOT_PUBLIC_URL` (written into generated `config.json` as `obot_base_url`).

### F-18 Settings ✅
- Profile, logout, GitHub installations (`GET /github/installations`), defaults (embedding, answer LLM, PR branch name `obot/setup`), theme, account deletion (`DELETE /users/me` with `{"confirm":"삭제"}` → deletes RAGs, documents, bots, keys; merged code in repos remains).

### F-19 OBot guide chat ✅
Decided 2026-12-22. The web client's help window ("OBot 도우미") asks how to use OBot.
- `POST /guide/chat` forwards the question and up to 6 earlier turns to the OBot guide chatbot, a chatbot OBot generated for itself (`team-Aing/Obot-chatbot`). It runs as its own container on the same server and listens on `127.0.0.1` only; `OBOT_GUIDE_URL` is its bot chat URL.
- Public: the landing page shows the window before login. No CSRF header, because nothing is changed or stored. Questions and answers are neither stored nor logged.
- Limits, all checked before the chatbot is called: per caller (the signed-in user, else the client address) 10 per minute and 200 per day; in total 30 per minute and 2,000 per day; at most 3 answers at a time (2 per caller), so users' chatbots keep the shared model. The body must be sent as `application/json`, so another website cannot use up the limits through its visitors. Over a limit → `429 RATE_LIMITED`. The client address comes from `X-Forwarded-For` only when the request came from the HTTPS relay (`OBOT_RELAY_IP`), which overwrites that header.
- The reply has only the answer (at most 4,000 characters). Not configured, busy, failing or slower than 60 s → `503 GUIDE_UNAVAILABLE`, without the reason; the server logs only the error type or status.
- The web client falls back to its built-in answers when the API fails.

---

## 7. API Reference (OBot Server)

### 7.1 Conventions

- Base path: none (paths below are absolute). JSON in/out unless multipart is stated.
- Auth: session cookie + `X-OBot-CSRF` header on state-changing requests, unless stated otherwise (§4.2).
- IDs are prefixed strings: `u_`, `rag_`, `doc_`, `bot_`, `pr_`.
- Timestamps: ISO 8601 UTC (`2026-12-10T07:00:00Z`).
- **Error body (all errors):**
  ```json
  {"error": {"code": "INVALID_FILE", "message": "human-readable, Korean OK"}}
  ```
- **Error codes:**

| HTTP | `code` | When |
|---|---|---|
| 400 | `VALIDATION_ERROR` | Bad input, missing documents/target, wrong state |
| 400 | `BOT_INVALID` | A bot the PR would ship has an invalid slug or no documents; the body lists `bots: [{bot_id, name}]` |
| 401 | `UNAUTHORIZED` | No/invalid session or embed key |
| 403 | `FORBIDDEN` | Not admin, no repo write permission |
| 403 | `ACCOUNT_SUSPENDED` | The signed-in user is suspended; `message` holds the reason (F-20) |
| 404 | `NOT_FOUND` | Missing or not owned |
| 405 | `METHOD_NOT_ALLOWED` | Wrong HTTP method on a known path |
| 409 | `CONFLICT` / `BRANCH_EXISTS` / `SLUG_CONFLICT` | PR in progress, duplicate name (two requests at once), branch exists, slug taken in target repo, repo already targeted by another RAG, non-draft cancel |
| 409 | `BOT_LIMIT` | Non-admin user already owns 3 bots (decided 2026-12-22) |
| 413 | `FILE_TOO_LARGE` | Upload over limit |
| 422 | `INVALID_FILE` | Unsupported/unparseable file |
| 429 | `RATE_LIMITED` | Rate/usage limit |
| 500 | `INTERNAL_ERROR` | Unexpected server error; details are logged, never returned |
| 502 | `GITHUB_ERROR` / `LLM_ERROR` / `EMBED_ERROR` | Upstream failure (`EMBED_ERROR`: the OBot embedding server failed during a PR job) |
| 503 | `SERVICE_UNAVAILABLE` | A dependency (MySQL) is down — `GET /health` only |
| 503 | `EMBED_UNAVAILABLE` | An `obot`-mode PR was requested while the server has no `OBOT_EMBED_SERVER_URL` |
| 503 | `LLM_UNAVAILABLE` | OBot LLM busy or not configured (F-15a) |
| 503 | `GUIDE_UNAVAILABLE` | The guide chatbot is busy, failing or not configured (F-19) |

### 7.2 Endpoint index

Task: **1** = Lee Geonwoo (이건우), **2** = Shin Mingi (신민기). See §14 for the full split.

| # | Method | Path | Feature | Auth | MVP | Task |
|---|---|---|---|---|:-:|:-:|
| 1 | GET | `/auth/github/login` | F-02 | public | ✅ | 2 |
| 2 | GET | `/auth/github/callback` | F-02 | public | ✅ | 2 |
| 3 | POST | `/auth/logout` | F-02 | user | ✅ | 2 |
| 4 | GET | `/users/me` | F-02 | user | ✅ | 2 |
| 5 | GET | `/dashboard/summary` | F-03 | user | ⏳ | 2 |
| 6 | POST | `/rags` | F-04 | user | ✅ | 1 |
| 7 | PUT | `/rags/{rag_id}/embedding` | F-04 | user | ✅ | 1 |
| 8 | DELETE | `/rags/{rag_id}` | F-04 | user | ✅ | 2 |
| 9 | PATCH | `/rags/{rag_id}` | F-05 | user | ✅ | 2 |
| 10 | POST | `/rags/{rag_id}/documents` | F-05, F-09 | user | ✅ | 1 |
| 11 | GET | `/github/repos` | F-06 | user | ✅ | 2 |
| 12 | GET | `/github/repos/{owner}/{repo}/branches` | F-06 | user | ✅ | 2 |
| 13 | PUT | `/rags/{rag_id}/target` | F-06 | user | ✅ | 1 |
| 14 | GET | `/rags/{rag_id}/summary` | F-07 | user | ✅ | 2 |
| 15 | POST | `/rags/{rag_id}/pull-requests` | F-07, F-09, F-13 | user | ✅ | 1 |
| 16 | GET | `/pull-requests/{pr_id}` | F-07 | user | ✅ | 2 |
| 17 | GET | `/rags` | F-08 | user | ✅ | 2 |
| 18 | GET | `/rags/{rag_id}` | F-09 | user | ✅ | 2 |
| 19 | PUT | `/rags/{rag_id}/documents/{doc_id}` | F-09 | user | ✅ | 1 |
| 20 | PATCH | `/rags/{rag_id}/documents/{doc_id}` | F-09 | user | ✅ | 2 |
| 21 | DELETE | `/rags/{rag_id}/documents/{doc_id}` | F-09 | user | ✅ | 1 |
| 22 | GET | `/rags/{rag_id}/api-key` | F-10 | user | ✅ | 2 |
| 23 | POST | `/rags/{rag_id}/api-key/rotate` | F-10 | user | ✅ | 1 |
| 24 | GET | `/rags/{rag_id}/api-key/usage` | F-10 | user | ⏳ | 2 |
| 25 | POST | `/bots/prompt-draft` | F-12 | user | ✅ | 1 |
| 26 | POST | `/bots` | F-12 | user | ✅ | 2 |
| 27 | GET | `/bots` | F-13 | user | ✅ | 2 |
| 28 | GET | `/bots/{bot_id}` | F-13 | user | ✅ | 2 |
| 29 | PATCH | `/bots/{bot_id}` | F-13 | user | ✅ | 1 |
| 30 | DELETE | `/bots/{bot_id}` | F-13 | user | ❌ | 2 |
| 31 | GET | `/admin/stats` | F-16 | admin | ✅ | 1 |
| 32 | GET | `/admin/recent` | F-16 | admin | ✅ | 1 |
| 33 | POST | `/embed/v1/embeddings` | F-15 | embed key | ✅ | 1 |
| 34 | GET | `/github/installations` | F-18 | user | ✅ | 2 |
| 35 | GET | `/users/me/settings` | F-18 | user | ✅ | 2 |
| 36 | PATCH | `/users/me/settings` | F-18 | user | ✅ | 2 |
| 37 | DELETE | `/users/me` | F-18 | user | ✅ | 2 |
| 40 | POST | `/github/webhook` | F-14 | GitHub signature | ✅ | 2 |
| 41 | GET | `/github/app/setup` | F-06 | user | ✅ | 2 |
| 42 | GET | `/health` | F-17 | public | ✅ | 2 |
| 43 | POST | `/rags/{rag_id}/llm-key` | F-10 | user | ✅ | 1 |
| 44 | POST | `/llm/v1/chat/completions` | F-15a | llm key | ✅ | 1 |
| 45 | GET | `/admin/claude-usage` | F-16 | admin | ✅ | 1 |
| 46 | POST | `/guide/chat` | F-19 | public | ✅ | 1 |
| 47 | GET | `/admin/users` | F-20 | admin | ✅ | 1 |
| 48 | POST | `/admin/users/{user_id}/suspend` | F-20 | admin | ✅ | 1 |
| 49 | POST | `/admin/users/{user_id}/unsuspend` | F-20 | admin | ✅ | 1 |
| 50 | GET | `/admin/contents` | F-20 | admin | ✅ | 1 |
| 51 | DELETE | `/admin/bots/{bot_id}` | F-20 | admin | ✅ | 1 |
| 52 | DELETE | `/admin/rags/{rag_id}` | F-20 | admin | ✅ | 1 |
| 53 | GET | `/admin/keys` | F-20 | admin | ✅ | 1 |
| 54 | POST | `/admin/keys/{key_id}/revoke` | F-20 | admin | ✅ | 1 |
| 55 | GET | `/admin/failures` | F-20 | admin | ✅ | 1 |

### 7.3 Endpoint details

#### Auth & user

**`GET /auth/github/login`** → `302` to the GitHub App user authorization page.

**`GET /auth/github/callback?code&state`** → verify `code`/`state`, create session. `302 /welcome` (new user) or `302 /` + `Set-Cookie`.

The login endpoint accepts an optional `next` query param (a relative path only) for the redirect after linking.

**`POST /auth/logout`** → `204`.

**`GET /users/me`**
```json
{"user_id":"u_1","github_login":"lkw-k","name":"...","avatar_url":"...","role":"user","is_new":true,"github_connected":true}
```

**`GET /dashboard/summary`** ⏳
```json
{"rag_count":3,"bot_count":2,"onboarding":{"rag_created":true,"bot_created":false,"pr_merged":false},"recent_prs":[]}
```

#### RAG wizard

**`POST /rags`**
```json
// request (one of)
{"embedding_mode":"obot"}
{"embedding_mode":"user","provider":"openai","model":"text-embedding-3-small"}
// 201
{"rag_id":"rag_8f2k","status":"draft","embedding_mode":"obot"}
```

**`PUT /rags/{rag_id}/embedding`** (draft only) — same request as above.
```json
// 200
{"embedding_mode":"obot","env_keys":["OBOT_EMBED_KEY"]}
```

**`PATCH /rags/{rag_id}`**
```json
// request
{"name":"상품 안내"}
// 200
{"rag_id":"rag_8f2k","name":"상품 안내","suggested_branch":"obot/sangpum-annae"}
```
A duplicate name gets a free suffix; the response has the name that was saved (F-05).

**`DELETE /rags/{rag_id}?shipped=true`** → `204`. `shipped` (default `false`) must be `true` to delete a RAG that is not `draft`, so quitting the wizard (a plain `DELETE`) never drops a shipped one. Deletes the RAG with its documents, cached fills and vectors, bots, PR records, usage, and keys (the keys stop working at once), and releases its name and repo (F-06). Nothing changes on GitHub: merged code and branches stay, and the user removes them. An open PR stays open on GitHub and OBot stops following it. 409: a PR of this RAG is `creating`; a RAG that is not `draft` still has bots (delete them first) or `shipped` is not `true`.

**`POST /rags/{rag_id}/documents`** — multipart `files[]`, `names[]` (optional; default = filename). Always `200` with per-document results: A document deleted while the request runs is an error result with code `NOT_FOUND`; the RAG itself deleted → 404.
```json
{"documents":[
  {"doc_id":"doc_1","name":"상품 목록","slug":"products","filename":"products.csv","format":"csv","records":128,"fields":9,"status":"ok"},
  {"doc_id":"doc_3","name":"배송 정책","slug":"shipping","filename":"shipping.jsonl","format":"jsonl","status":"processing","progress":60},
  {"doc_id":null,"filename":"notes.txt","status":"error","error":{"code":"INVALID_FILE","message":"JSON·JSONL·CSV만 올릴 수 있어요"}}
]}
```

**`GET /github/repos?page&q`**
```json
{"repos":[{"full_name":"acme/shop-api","default_branch":"main","private":true,"language":"Python","fastapi_app":"app/main.py","pushed_at":"2026-12-10T05:00:00Z","recently_used":true}],
 "install_url":"https://github.com/apps/obot/installations/new"}
```

**`GET /github/repos/{owner}/{repo}/branches`**
```json
{"branches":["main","dev"]}
```

**`PUT /rags/{rag_id}/target`**
```json
{"repo":"acme/shop-api","base_branch":"main","head_branch":"obot/sangpum-annae","auto_router":true}
```
`200` echoes the request (with `auto_router` forced to `false` if no FastAPI app), plus `"slug_renames": [{"doc_id":"doc_1","from":"products","to":"products-2"}]` when slugs were auto-renamed (§5.3). 403 if no write permission. 409 `CONFLICT` if another RAG already targets the repo (F-06).

**`GET /rags/{rag_id}/summary`**
```json
{"name":"상품 안내",
 "documents":[{"name":"상품 목록","filename":"products.csv","records":128}],
 "embedding_mode":"obot",
 "target":{"repo":"acme/shop-api","base_branch":"main","head_branch":"obot/sangpum-annae","auto_router":true},
 "env_text":"OBOT_EMBED_KEY=obk_live_xxxx\nANTHROPIC_API_KEY=\nOPENAI_API_KEY=\nGEMINI_API_KEY=\nOBOT_LLM_KEY="}
```

#### Pull requests

**`POST /rags/{rag_id}/pull-requests`**
```json
// request (one of)
{"type":"create"}
{"type":"update"}
{"type":"bot","bot_id":"bot_5"}
{"type":"create","head_branch":"obot/sangpum-annae-2"}   // retry after BRANCH_EXISTS
{"type":"create","confirm_public":true}                  // required when the repo is public
// 202 (slug_renames only lists never-shipped documents renamed away from the base branch, §5.3)
{"pr_id":"pr_31","status":"creating","branch":"obot/sangpum-annae",
 "slug_renames":[{"doc_id":"doc_1","from":"faq","to":"faq-2"}]}
// 409 BRANCH_EXISTS
{"error":{"code":"BRANCH_EXISTS","message":"...","suggested_branch":"obot/sangpum-annae-2"}}
```
- `create` is for a RAG that has never merged; after the first merge (or to add to an open PR) use `update`.
- 400: no documents, no target, a document `processing`/`error`, public repo without `confirm_public`, `bot` before the first merge, `create` after the first merge, `update`/`bot` with nothing pending, `BOT_INVALID`.
- 409: a PR of this RAG is `creating`; `BRANCH_EXISTS` only for a branch no PR of this RAG owns. A failed PR's branch is reused (new commit on top). After a merged/closed PR the next branch gets a free suffix automatically.
- 503 `EMBED_UNAVAILABLE` for `obot` mode when the embedding server is not configured.

**`GET /pull-requests/{pr_id}`**
```json
{"pr_id":"pr_31","status":"open","number":12,
 "url":"https://github.com/acme/shop-api/pull/12","branch":"obot/sangpum-annae",
 "progress":{"step":"open_pr","done":4,"total":4},
 "files":[{"path":"obot_rag/data/products/config.json","kind":"generated"},{"path":".env.example","kind":"env_names"}],
 "mergeable":true,"error":null}
```
`files[].kind`: `template` | `generated` | `env_names` | `router` | `dependency` | `bot`.

#### RAG management

**`GET /rags`**
```json
{"rag_count":3,"document_count":6,
 "rags":[{"rag_id":"rag_8f2k","name":"상품 안내","document_count":3,"embedding_mode":"obot","repo":"acme/shop-api","status":"pr_open","pr_number":12,"updated_at":"2026-12-10T07:00:00Z"}]}
```

**`GET /rags/{rag_id}`**
```json
{"rag_id":"rag_8f2k","name":"상품 안내",
 "documents":[{"doc_id":"doc_1","name":"상품 목록","slug":"products","filename":"products.csv","records":128,"changed":false,"endpoint":"/obot/rag/products/chat"}],
 "pending_changes":1,"embedding_mode":"obot","target":{},"pull_requests":[]}
```

**`PUT /rags/{rag_id}/documents/{doc_id}`** — multipart `file`.
```json
{"doc_id":"doc_1","status":"ok","records":1300}
```

**`PATCH /rags/{rag_id}/documents/{doc_id}`**
```json
// request
{"name":"자주 묻는 질문"}
// 200
{"doc_id":"doc_2","name":"자주 묻는 질문","slug":"faq"}
```

**`DELETE /rags/{rag_id}/documents/{doc_id}`** → `204`.

#### Keys

**`POST /rags/{rag_id}/llm-key`** → `200`, same body as `GET …/api-key?kind=llm`; issues the key if the RAG has none, else returns the active one.

**`GET /rags/{rag_id}/api-key?kind=embed|llm`** (`embed`: 404 if not `obot` mode; either: 404 if no active key)
```json
{"env_name":"OBOT_EMBED_KEY","key":"obk_live_xxxx","created_at":"2026-12-10T07:00:00Z"}
```

**`POST /rags/{rag_id}/api-key/rotate`**
```json
{"key":"obk_live_yyyy","revoked_key_prefix":"obk_live_ab12"}  // null if there was no active key
```

**`GET /rags/{rag_id}/api-key/usage?from&to`** ⏳
```json
{"requests":5120,"tokens":812000,"daily":[]}
```

#### Bots

**`POST /bots/prompt-draft`**
```json
// request
{"name":"쇼핑 도우미","rag_id":"rag_8f2k","doc_ids":["doc_1","doc_2"],"role":"쇼핑몰 상품 안내 봇","tone":"friendly","language":"ko"}
// 200
{"system_prompt":"너는 [쇼핑몰 이름]의 상품 안내 도우미 \"쇼핑 도우미\"야. ..."}
```

**`POST /bots`**
```json
// request
{"name":"쇼핑 도우미","slug":"shopping","rag_id":"rag_8f2k","doc_ids":["doc_1","doc_2"],"role":"...","tone":"friendly","language":"ko","system_prompt":"..."}
// 201
{"bot_id":"bot_5","name":"쇼핑 도우미","slug":"shopping","status":"draft","endpoint":"/obot/bots/shopping/chat"}
```

**`GET /bots`**
```json
{"pending_count":1,
 "bots":[{"bot_id":"bot_5","name":"쇼핑 도우미","slug":"shopping","rag_name":"상품 안내","documents":["상품 목록","자주 묻는 질문"],"repo":"acme/shop-api","status":"modified","pr_number":null,"endpoint":"/obot/bots/shopping/chat"}]}
```

**`GET /bots/{bot_id}`**
```json
{"bot_id":"bot_5","name":"쇼핑 도우미","slug":"shopping","rag_id":"rag_8f2k","doc_ids":["doc_1","doc_2"],"role":"...","tone":"friendly","language":"ko","system_prompt":"...","status":"modified","updated_at":"..."}
```

**`PATCH /bots/{bot_id}`** — partial update; `200` returns the bot detail; sets `status: modified` when a value changes (a `draft` bot stays `draft`).

**`DELETE /bots/{bot_id}`** ❌ → `204`. The last bot of a RAG takes the RAG along and needs `?with_data=true`, else 409 (F-13).

#### Admin

**`GET /admin/stats?period=7d|30d|all`**
```json
{"period":"30d","users":120,"rags":85,"documents":240,"bots":60,"pull_requests":95,"embedding_tokens":812000}
```

**`GET /admin/claude-usage?period=7d|30d|all`**
```json
{"period":"30d","requests":42,"input_tokens":310000,"output_tokens":52000,"estimated_cost_usd":1.14,
 "by_purpose":[{"purpose":"fill","requests":38,"input_tokens":300000,"output_tokens":48000,"estimated_cost_usd":1.08}],
 "daily":[{"day":"2026-12-20","requests":5,"input_tokens":40000,"output_tokens":6000,"estimated_cost_usd":0.14}],
 "month":{"estimated_cost_usd":0.92,"budget_usd":20.0},
 "unpriced_models":[]}
```
`by_purpose` lists only purposes with calls. Costs are rounded to cents.

**`GET /admin/recent?limit`**
```json
{"rags":[{"name":"상품 안내","user":"lkw-k","document_count":3,"embedding_mode":"obot","created_at":"..."}],
 "bots":[{"name":"쇼핑 도우미","user":"lkw-k","rag_name":"상품 안내","created_at":"..."}]}
```

**Admin lists (F-20):** all take `?q` (search, optional, at most 255 characters), `?limit` (default 50, 1–100) and `?offset` (default 0, at most 1,000,000), newest first, and return `{"items": [...], "total": n}` where `total` counts every match. `q` searches the user's login and name, plus: bot and RAG name (contents), prefix and RAG name (keys), target, code and message (failures). `user` is the GitHub login, or the name when no login is set. An unknown filter value or a value out of range → 400.

**`GET /admin/users?status=all|active|suspended`**
```json
{"items":[{"user_id":"u_1a2b","login":"lkw-k","name":"이건우","avatar_url":null,"role":"user","bot_count":2,"rag_count":1,
  "created_at":"...","suspended_at":null,"suspended_reason":null,"github_url":"https://github.com/lkw-k"}],"total":1}
```
`github_url` is `"https://github.com/{login}"` when `login` is set, `null` otherwise.

**`POST /admin/users/{user_id}/suspend`** `{"reason":"..."}` → `204`. Suspending an already suspended user → 409. **`POST /admin/users/{user_id}/unsuspend`** → `204`; not suspended → 409.

**`GET /admin/contents?type=all|bot|rag`**
```json
{"items":[{"type":"bot","id":"bot_1a2b","name":"쇼핑 도우미","user":"lkw-k","rag_name":"상품 안내","document_count":3,"bot_count":1,
  "status":"merged","deletes_data":true,"created_at":"..."}],"total":1}
```
`document_count` and `bot_count` are those of the RAG. `deletes_data` is `true` for a bot that is the last one of its RAG. A draft RAG's `name` may be `null`.

**`DELETE /admin/bots/{bot_id}`**, **`DELETE /admin/rags/{rag_id}`** → `204`. A bot whose `deletes_data` is `true` needs `?with_data=true`, else 409 (F-20).

**`GET /admin/keys?kind=all|embed|llm`**
```json
{"items":[{"key_id":"key_1a2b","prefix":"obk_live_ab12","kind":"embed","user":"lkw-k","rag_name":"상품 안내",
  "created_at":"...","last_used_at":null,"revoked_at":null}],"total":1}
```

**`POST /admin/keys/{key_id}/revoke`** `{"reason":"..."}` → `204`.

**`GET /admin/failures?kind=all|upload|embedding|pull_request`**
```json
{"items":[{"failure_id":"fail_1a2b","kind":"upload","user":"lkw-k","target":"notes.json","code":"INVALID_FILE",
  "message":"JSON 형식이 올바르지 않아요","created_at":"..."}],"total":1}
```

#### Embedding

**`POST /embed/v1/embeddings`** — Header `Authorization: Bearer {OBOT_EMBED_KEY}`
```json
// request
{"model":"obot-embed","input":["질문 텍스트"]}
// 200
{"object":"list","data":[{"index":0,"embedding":[0.012,-0.034]}],"model":"obot-embed","usage":{"total_tokens":12}}
```

#### Guide

**`POST /guide/chat`** — public, no CSRF header (F-19).
```json
// request: message 1–200 characters; history optional, at most 6 turns of 1–1000 characters
{"message":"엑셀 파일도 되나요?","history":[{"role":"user","content":"어떤 파일을 올려요?"},{"role":"assistant","content":"JSON, JSONL, CSV예요."}]}
// 200
{"answer":"엑셀은 CSV로 저장해서 올려 주세요."}
```
400 bad input (unknown fields included), 429 `RATE_LIMITED`, 503 `GUIDE_UNAVAILABLE`.

#### Health

**`GET /health`** (public, no session) → `200 {"status":"ok","db":"ok"}`, or `503` with the standard error body (`SERVICE_UNAVAILABLE`) when MySQL is unreachable. Used by the Docker healthcheck and the CD health poll (§16.2). Not to be confused with `/obot/health`, which belongs to the generated code (§9.2).

#### GitHub App

**`POST /github/webhook`** — GitHub App webhook. Verify `X-Hub-Signature-256` with `GITHUB_WEBHOOK_SECRET` (constant-time); invalid, missing, or no secret configured → 401 (fail closed). Body over 25 MB → 413; signed non-JSON → 400. Handle `pull_request` (closed/merged → §5.2), `installation` and `installation_repositories` (refresh the cached installation list). Idempotent by `X-GitHub-Delivery` id. Respond `204` quickly and process asynchronously.

**`GET /github/app/setup?installation_id&setup_action`** — the App's "Setup URL" after install/update. Refresh the user's installations via `GET /user/installations`, then `302` back to the wizard: `next`, else `state` (GitHub returns the install link's `?state=`; the client sets it to the wizard path, e.g. `/bots/new/repo`), else `/`. Both must be a same-site path (`/` not followed by `/` or `\`). When returning to a path, `setup_action=install|update` is appended so the wizard can confirm the new repos. The client opens the install link in the same tab, so the wizard draft (kept per tab) survives the round trip.

#### Settings ✅

**`GET /github/installations`**
```json
{"installations":[{"account":"acme","repo_count":3}],"install_url":"https://github.com/apps/obot/installations/new"}
```
**`GET /users/me/settings`** / **`PATCH /users/me/settings`** (partial)
```json
{"default_embedding":"obot","default_llm":"claude","pr_branch":"obot/setup","theme":"system"}
```
The values above are the defaults, returned until the user changes one. `default_embedding`: `obot` | `voyage` | `openai`; `default_llm`: `claude` | `openai` | `obot`; `pr_branch` matches `obot/{slug}`; `theme`: `system` | `light` | `dark`. Unknown fields or values → 400. PATCH returns the full settings. The defaults are only stored for now: the wizard does not read them yet (`pr_branch`: §12.0.1).
**`DELETE /users/me`** — body `{"confirm":"삭제"}` → `204`, and the session cookie is cleared. Any other body → 400. `409` while a PR of one of the user's RAGs is being created, or if a RAG was added meanwhile. Uploaded files are deleted too.

---

## 8. RAG Generation: Template + Claude Fill

**Core model: OBot provides the skeleton of every generated file; Claude only fills it in.**

- The OBot team writes and versions all templates in this repo.
- For each document, Claude (Sonnet, OBot's server key) receives the document's schema and samples and returns **values for the template slots** as structured JSON.
- OBot validates those values, then renders the templates with Jinja2.
- **Claude never writes code files and never changes fixed files.** Claude's output contains only data: field names, enum choices, numbers, and prose for prompts. All executable code comes from `templates/obot_rag/fixed/`.

### 8.1 Template layout (in this repo)

```
templates/
  VERSION                       # template version, written into generated config
  obot_rag/
    fixed/                      # copied as-is into the PR — no slots
      router.py                 # /obot/rag/{slug}/chat, /obot/bots/{slug}/chat, /obot/health
      loader.py                 # loads data/, config, chunking, prompts, bots
      chunker.py                # executes chunking.json
      store.py                  # loads .npy shards / user-mode cache; builds BM25 + in-memory SQLite at startup
      retriever.py              # hybrid search (keyword + embedding) fused with RRF
      query_router.py           # LLM classifies each question: search vs aggregate
      sql_agent.py              # aggregate questions: Text-to-SQL over read-only in-memory SQLite
      generator.py              # builds the final LLM call: system prompt + history + context
      embed_client.py           # OpenAI-compatible client (OBot or user base_url)
      llm/                      # Claude / OpenAI / Gemini / OBot LLM adapters, picked by which key is set
    fill/                       # Jinja2 skeletons with slots filled from Claude's output
      config.json.j2
      chunking.json.j2
      prompt.md.j2
      routing.json.j2
      bot.md.j2
```

**Reference implementation:** `lkw-k/Obot` (commit `af1fa3a`) already has a working standalone pipeline. Port it rather than rewriting from scratch:
- `loader.py` and `schema.py` → OBot Server document parsing and schema analysis, which feed the Claude fill.
- `retriever.py` (RRF), `router.py`, `sql_agent.py`, `generator.py`, `bot.py`, and `llm/anthropic.py` / `llm/openai.py` → `templates/obot_rag/fixed/`. Replace hard-coded constants (system prompt, chunk format, top_k, routing) with reads from the generated `data/` files.
- `store.py` (Qdrant + SQLite file) → rewrite for the numpy index format (§9.1).
- `embedder.py` (bge-m3) → candidate model for the OBot embedding server (F-15), never shipped to user services.
- `builder.py` manifest/hash logic → reference for the PR pipeline cache.
- `llm/ollama.py`, `api/`, and `cli.py` are not used.

**Generated files live per document** (`obot_rag/data/{doc_slug}/…`), never as one shared file at the root of `data/`. That way a change PR touches only the affected documents, and slug uniqueness (§5.3) is enough to prevent collisions in a repo.

### 8.2 Slots Claude fills

| Template | Slots (per document unless noted) | Validation |
|---|---|---|
| `config.json.j2` | `id_field`, `text_fields[]` (go into embedding text), `numeric_fields[]`, `filter_fields[]` (metadata, not embedded), `display_fields[]`, `doc_summary` (1–2 lines), `default_top_k` (3–20), `query_task` (one English sentence for the Qwen3 query instruction, e.g. "Given a customer question, retrieve product records that answer it") | Every field name must exist in the parsed schema; `numeric_fields` must be numeric in ≥95% of sampled records; `id_field` unique in the document (fallback: row index); if records already have `_id` (e.g. a MongoDB export), `id_field` must be `_id` |
| `chunking.json.j2` | `strategy` ∈ `record` \| `record_split` \| `field_group`, `max_chars`, `overlap`, `record_template` (e.g. `"상품명: {name}\n가격: {price}"`) | Strategy from the enum only; `record_template` may reference existing fields only; `200 ≤ max_chars ≤ 4000`; `0 ≤ overlap < max_chars` |
| `prompt.md.j2` | `service_context`, `description`, `answer_rules[]`, `aggregate_hint` | Length limits; no key-like strings; no template syntax injected |
| `routing.json.j2` | Per document: `search_examples[]` and `aggregate_examples[]` (3–8 example questions each, written for this data, e.g. "제일 비싼 상품은?" → aggregate) | Each list non-empty; questions only, no SQL |
| `bot.md.j2` | `system_prompt` (from `POST /bots/prompt-draft`, edited by the user) | Deterministic parts (doc slugs, bot slug, tone, language) are filled by OBot, not by Claude |

Chunking is always **record-based**: one record is the smallest unit, and `record_split` only splits a long record while keeping its `id_field` on every piece. The strategy names map to fixed code in `chunker.py`; adding a strategy means changing the template, not the prompt.

### 8.3 Claude call rules

- **Input:** the parsed schema (field names, inferred types, null rate, distinct-count estimates), up to 20 sampled records (long values truncated), the document name, the filename, and the template's slot schema. **Never the full file.**
- **Output:** a structured JSON response (tool use / JSON schema) parsed into Pydantic models.
- **On validation failure:** retry up to 2 times with the validation errors included in the prompt. If it still fails, use the deterministic default (`strategy: record` (or `record_split` when a record exceeds `max_chars`), all string fields as `text_fields`, numeric columns as `numeric_fields`). Record `config_source: "default"` in `config.json` and surface it in the PR description.
- **Cache:** fill results are keyed by `(document content hash, template VERSION)` and reused on retries and unchanged documents. The cache lives in the document's own storage folder and is deleted with it.
- **Failure:** an Anthropic API error after retries ends the PR with `502 LLM_ERROR`. Parsed records are kept for the retry.
- **Untrusted input:** sampled record values are user data. Pass them as clearly delimited data, never as instructions, and rely on the slot validation above to reject anything outside the schema.

### 8.4 Pipeline steps

Runs as a background job for every PR (`create` / `update`; `bot` skips steps 1–2). Progress steps match §5.2.

1. **organize_documents**
   - Parse each document into records:
     - JSON: a top-level array of objects, or an object containing one array of objects. Anything else → `INVALID_FILE`.
     - JSONL: one JSON object per line. Blank lines are ignored; any invalid line → `INVALID_FILE` with its line number.
     - Two fields with the same name (CSV columns, JSON object keys, or keys that meet after flattening) → `INVALID_FILE` naming them, since keeping one would lose data. When a CSV has several columns without a name, they are dropped if empty and rejected if they hold values.
     - CSV: header row required; UTF-8 (BOM tolerated), then cp949 (Excel default in Korea).
     - Nested objects are flattened to dot keys (`price.amount`); arrays are kept as JSON strings. These flattened keys are the field names used by slots and by the SQLite table.
   - Compute `records` and `fields` (the union of keys/columns).
   - Run the Claude fill (§8.3) for `config.json`, `chunking.json`, `prompt.md`, and `routing.json`.
2. **build_index**
   - Chunk each document with `chunking.json`.
   - `obot` mode: OBot embeds the chunks with its own model and builds the index during the PR job.
   - `user` mode: OBot has no key, so it commits chunks without embeddings; the generated code embeds them at service startup with the user's endpoint and caches the result locally (§9.1 index format).
3. **commit_branch** — render templates, create the head branch from the base, and commit all files in one commit.
4. **open_pr** — open the PR. The description covers what was added, which keys to set in `.env`, any `config_source: default` documents, and next steps (set keys → review & merge → call the chatbot).

Rules:
- Cache normalized records, fill results, and the index per document content hash; reuse them on retry.
- Never write any key value into any committed file.
- Only one in-progress PR per RAG.
- Every generated `config.json` includes `obot_template_version`.
- Document bookkeeping: the job sets `documents.shipped = true` on every document it commits, and copies `rags.deleted_slugs` into `pull_requests.removed_slugs` while removing those `obot_rag/data/{slug}/` folders (a missing folder is not an error). The merge webhook clears exactly `removed_slugs` from `rags.deleted_slugs`.

### 8.5 Retrieval behavior required in generated code

- **Hybrid search:** keyword (e.g. BM25) + semantic (embedding) combined.
- **Routing:** `query_router.py` decides whether a question is `search` or `aggregate`, using the example questions in `routing.json`.
  - **Embedding shortcut (decided 2026-12-21):** the question's query embedding is computed once and reused for search. If its best cosine match among the `search_examples` beats the best match among the `aggregate_examples` by at least the margin, the question is `search` and the answer LLM is not called. The example embeddings are computed once per document and kept in memory.
  - Otherwise, the answer LLM decides (JSON mode, few-shot examples). If routing fails or is ambiguous, fall back to `search`. An embedding failure never blocks an aggregate answer: routing then asks the LLM, and only a search reports the embedding error.
- **Aggregate questions** ("what's the most expensive item?") run over the **full** document data, not top-k chunks: at startup `records.jsonl` is loaded into an in-memory SQLite table (columns from `config.json`). The LLM writes one `SELECT`, which is executed with a read-only authorizer (SELECT only, no PRAGMA/ATTACH, row limit). The result rows become the answer context. If the SQL fails, fall back to search.
- Answers include `sources` (document filename, record id, score). For aggregate (SQL) answers `score` is `null`, and bot aggregate answers list no sources.

---

## 9. Generated PR Contents

| Path | Kind | Notes |
|---|---|---|
| `obot_rag/*.py`, `obot_rag/llm/` | template | Copied from `templates/obot_rag/fixed/` as-is |
| `obot_rag/data/{doc_slug}/config.json` | generated | Rendered from `config.json.j2` (§8.2) |
| `obot_rag/data/{doc_slug}/chunking.json` | generated | Rendered from `chunking.json.j2` (§8.2) |
| `obot_rag/data/{doc_slug}/prompt.md` | generated | Rendered from `prompt.md.j2` (§8.2) |
| `obot_rag/data/{doc_slug}/routing.json` | generated | Rendered from `routing.json.j2` (§8.2) |
| `obot_rag/data/{doc_slug}/manifest.json` | generated | Index manifest (see §9.1) |
| `obot_rag/data/{doc_slug}/records.jsonl` | generated | Normalized records, one per line |
| `obot_rag/data/{doc_slug}/chunks.jsonl` | generated | Chunk text + `record_id`, row-aligned with embeddings |
| `obot_rag/data/{doc_slug}/embeddings-NNN.f16.npy` | generated | `obot` mode only — embedding shards |
| `.gitattributes` | generated | Marks `*.npy` as binary + `linguist-generated` |
| `obot_rag/bots/{bot_slug}.md` | bot | Rendered from `bot.md.j2`: system prompt + selected doc slugs |
| `.env.example` | env_names | Key **names** only |
| `app/main.py` (detected path) | router | Exactly 2 lines (import + `include_router`) when `auto_router=true` |
| dependency file (`pyproject.toml` / `requirements.txt`) | dependency | Add required packages only |

- Bot PRs change only `obot_rag/bots/{bot_slug}.md`.
- Change PRs update only the affected `obot_rag/data/{doc_slug}/` folders (deleted documents → folder removed).
- **Edits to user files are idempotent:** the 2 router lines, `.env.example` names, `.gitignore` entry, and dependencies are added only if missing. A second PR to the same repo never duplicates them, and existing lines are never reordered or removed.

### 9.1 Index format (committed to the user's repo)

Goal: no extra infrastructure in the user's service (no vector DB server), portable across OS/Python versions, readable in PR diffs where possible, and under GitHub's file size limits.

| File | Format | Why |
|---|---|---|
| `manifest.json` (per document) | JSON: `obot_template_version`, `slug`, `embedding_mode`, `embedding_model` (versioned id, F-15), `dim`, `normalized: true`, `content_hash`, `chunk_count`, `shards[]` with SHA-256 checksums | The loader verifies that files match; a mismatch triggers a rebuild in `user` mode or a clear startup error in `obot` mode |
| `records.jsonl` | One normalized record per line | Text → reviewable in the PR diff; source for aggregate questions (§8.5) |
| `chunks.jsonl` | `{"i":0,"record_id":"12","text":"..."}` per line | Text; row `i` = embedding row `i` |
| `embeddings-NNN.f16.npy` | NumPy `float16`, shape `(n, dim)`, L2-normalized, sharded so each file is **≤ 45 MB** | Half the size of float32 with negligible retrieval loss; NumPy is the only dependency; stays under GitHub's 50 MB warning / 100 MB hard limit |

Runtime (generated code):
- **Vector search:** exact cosine similarity by NumPy matrix product over the loaded shards. This is fast enough for the 50 MB upload limit (tens of thousands of chunks), so there is no FAISS or vector DB dependency.
- **Keyword search:** a BM25 index built in memory at startup from `chunks.jsonl` (not committed).
- **Hybrid:** combine the two scores with reciprocal rank fusion.
- **`user` mode:** no `.npy` files are committed. On first startup the service embeds `chunks.jsonl` through the user's endpoint and writes shards to a local cache dir (`OBOT_CACHE_DIR`, default `.obot_cache/`, added to `.gitignore`), keyed by `content_hash` + model. Later startups reuse the cache.
- Rejected alternatives: FAISS/Chroma/LanceDB files (binary, version-coupled, extra native deps); SQLite (binary diffs, no vector search without extensions); pickle (unsafe to load).

### 9.2 Runtime API exposed by generated code (in the user's service)

| Method | Path | Body / Response |
|---|---|---|
| POST | `/obot/rag/{doc_slug}/chat` | Req `{"message":"환불 규정 알려줘","history":[{"role":"user","content":"..."}],"top_k":5}` → `{"answer":"...","sources":[{"document":"faq.csv","record_id":"12","score":0.83}]}` |
| POST | `/obot/bots/{bot_slug}/chat` | Same as above; uses bot system prompt + bot's documents |
| GET | `/obot/health` | `{"status":"ok","embedding_key":true,"llm":"claude","rags":["products","faq","shipping"],"bots":["shopping"]}` (public) |

Auth on chat endpoints is decided by the user's service.

Chat errors: answer LLM busy or rate-limited (HTTP 429, 503 or 529, e.g. OBot's shared model is full) → `503 {"detail":"answer LLM is busy"}` with `Retry-After: 5`; other answer LLM failures → `502 {"detail":"answer LLM request failed"}`; index still warming up → 503 (§12.0).

### 9.3 User service `.env`

| Var | Required | Notes |
|---|:-:|---|
| `OBOT_EMBED_KEY` | when `obot` mode | Per-RAG key `obk_live_...`, filled in by the summary step |
| `OBOT_EMBED_BASE_URL` | optional | OBot embedding API base URL including `/embed/v1` (OpenAI-style base; `/embeddings` is appended); the generated code defaults to OBot's production URL |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `GEMINI_API_KEY` / `OBOT_LLM_KEY` | one of | Answer LLM; if several are set, the first in this order is used. Claude/GPT/Gemini keys are never sent to OBot. |
| `OBOT_LLM_MODEL` | optional | Model name |
| `EMBED_BASE_URL` | when `user` mode | Any OpenAI-compatible embeddings endpoint (e.g. `https://api.openai.com/v1`) |
| `EMBED_API_KEY` | when `user` mode | User's embedding key — never sent to OBot |
| `EMBED_MODEL` | when `user` mode | Model name; must match the model used for every startup (manifest checks it) |
| `OBOT_CACHE_DIR` | optional | `user` mode embedding cache, default `.obot_cache/` |

The generated code picks the answer LLM by which key is set.

---

## 10. Security Requirements

- No key value (OBot or user) in any PR, log line, error message, or analytics event. Log key **prefixes** only.
- OBot embed keys: high-entropy random, `obk_live_` prefix, stored encrypted at rest (key from server env); constant-time comparison on verify; revoked keys rejected immediately.
- `user` embedding mode: the API must reject any key field.
- GitHub App installation tokens: short-lived, never persisted beyond expiry.
- Ownership checks on every resource (404 for non-owned).
- Admin management (F-20): the role is checked on the server for every `/admin/*` request, state changes need the CSRF header, and each action is logged. Key values and document content are never returned to an admin.
- Uploaded files: enforce size limit before full read; parse with safe parsers only; never execute content.
- OAuth `state` verification; session cookies HttpOnly + Secure + SameSite.
- Rate-limit the embedding and OBot LLM APIs per RAG, not per key, so rotation does not reset them (429). Values are set before release; not enforced until then (§12.0).
- GitHub user tokens: encrypted at rest, used only for listing installations/repos.
- Webhooks: signature verified, deliveries de-duplicated.
- Public target repos require explicit confirmation before committing user data (F-06).

---

## 11. Non-Functional Requirements

- PR job: typical ~30 s; survives client disconnect; idempotent retries.
- Prompt draft: typical ~10 s.
- Document parsing streams progress for large files.
- All endpoints have Pydantic request/response models; OpenAPI auto-docs must match §7.
- Test coverage: every AC in §6 has at least one test. External services (GitHub, Anthropic, embedding model) are mocked in tests.

---

## 12. Decisions & Open Questions

### 12.0 Decided (2026-12-10, 2026-12-11)

| Topic | Decision |
|---|---|
| Stack | Python + FastAPI + MySQL |
| Generation model | OBot templates + Claude fills slots (§8) |
| Upload limit | 50 MB per file, 100 MB per user in total (decided 2026-12-12), no record-count limit for now |
| OBot key storage | Reversible encryption (re-copy allowed) |
| Embed key unit | One key per RAG (`obk_live_...`). The settings screen's per-account token is dropped. |
| Login method | GitHub only; DataGSM removed |
| Document slug | From filename |
| Slug collisions | Unique per target repo; auto-rename before first merge, 409 after (§5.3) |
| Rate / usage limits | Embedding and OBot LLM limits per RAG and key kind (requests/min, tokens/day, free tier) are set after testing, before release (decided 2026-12-11). Build the env-configured mechanism; no limit is enforced until values are set |
| RAGs per repo | One RAG per target repo (option A, decided 2026-12-11). Hold from target save in any status, unique GitHub repo id, released by target change / RAG delete (§7.3) / account delete (F-06). `PUT /rags/{id}/target` returns 409 if another RAG targets it; add documents to that RAG instead (F-06) |
| GitHub App permissions | Minimum for PRs: `contents: write`, `pull_requests: write`, `metadata: read` |
| User embedding | Any OpenAI-compatible endpoint, user's responsibility; OBot keeps no provider list |
| User-mode embedding timing | At user service startup, cached locally |
| Index format | JSONL + sharded float16 `.npy` + manifest (§9.1) |
| OBot embedding model | Qwen3-Embedding-4B → `obot-embed` (1024 dims) |
| OBot LLM model | gemma-4-26b-a4b-it, OpenAI-compatible `/llm/v1/chat/completions` |
| OBot LLM key | Separate from the embed key, issued on request, so a RAG can use OBot embedding, the OBot LLM, or both (decided 2026-12-15, F-10) |
| Before release | The school gemma server runs with a refusal-reducing control vector for other work; OBot must use a gemma instance without it before release (decided 2026-12-15) |
| Template runtime | Index loads when `obot_rag.router` is imported (`obot` mode manifest/checksum mismatch = boot error); `user` mode embeds in a background thread and chat returns 503 "obot index is warming up" until ready; bot aggregate = one in-memory SQLite table per document; manifest `content_hash` = SHA-256 of `chunks.jsonl`; chat `message` and each history `content` ≤ 1000 chars; generated Text-to-SQL uses a SQL function allowlist + nesting cap |
| Admin suspension | Suspending also stops the user's OBot keys, without revoking them; the user sees the reason; failure log kept 90 days (decided 2026-12-23, F-20) |
| Work split | Task 1 = Lee Geonwoo, Task 2 = Shin Mingi (§14) |

### 12.0.1 Still open (ask before implementing)

1. **PR branch default:** settings `pr_branch` (`obot/setup`) vs wizard default `obot/{romanized-name}`. Use the setting as a prefix? (Settings are not MVP; use the wizard default for now.)

### 12.1 README inconsistencies (fixed 2026-12-10)

`README.md` now follows this spec: env vars (§9.3), per-document chat path `/obot/rag/{doc_slug}/chat` (§9.2), wizard order embedding → upload (F-04, F-05), GitHub App in MVP (§4.2). Keep README in step when these sections change.

---

## 13. Suggested Build Order

1. **Foundation** — project skeleton, config, DB + migrations, error model (§7.1), auth (F-02), `/users/me`.
2. **RAG core** — F-04, F-05 (parsers + async parsing), F-08, F-09 CRUD.
3. **GitHub** — App installation, repo/branch listing, FastAPI detection, target (F-06).
4. **Keys & embedding** — F-10, F-15.
5. **Templates** — `templates/obot_rag/fixed/` code + `fill/` skeletons + slot schemas (§8.1–8.2). Test that rendering with default slot values produces a working chatbot.
6. **Generation & PR** — Claude fill (§8.3), pipeline (§8.4), PR job + polling (F-07, F-14), webhooks for status sync.
7. **Bots** — F-11 → F-13, bot PRs.
8. **Admin & deploy** — F-16, F-17, F-20.
9. Later — ⏳ and ❌ items.

---

## 14. Work Split — Task 1 / Task 2

Two backend developers work in parallel. Endpoint ownership follows the Notion API spec (§7.2 `Task` column). Agents working for one task must not change the other task's modules without saying so in the PR.

### Task 1 — Lee Geonwoo (이건우): RAG engine, generation, AI

| Area | Scope |
|---|---|
| Templates | `templates/obot_rag/fixed/` (generated chatbot code) and `fill/` skeletons, slot schemas + validation, default slots, renderer (§8.1–8.2, §9) |
| Document processing | Upload endpoint, JSON/JSONL/CSV parsing (async, progress), flattening, schema analysis (port `lkw-k/Obot` `loader.py` / `schema.py`), replace/delete (#10, #19, #21) |
| RAG setup | `POST /rags`, embedding mode change, target save incl. slug-collision + public-repo checks (#6, #7, #13) |
| Generation pipeline | Claude fill (§8.3), chunking, index build (JSONL + `.npy` shards + manifest), commit + open PR job, open-PR reuse, retry/cache (#15, §8.4) |
| OBot models | Embedding server `POST /embed/v1/embeddings` with Qwen3-Embedding-4B (`obot-embed`), OBot LLM proxy for gemma-4-26b-a4b-it, per-key usage + rate limits (#33, F-15) |
| Keys | Key issue, encryption, verify, rotate (#23) |
| Bots (AI side) | Prompt draft with Claude, bot edit (#25, #29) |
| Admin | Stats and recent lists (#31, #32), admin management endpoints (#47–55) and the calls that write the failure log (F-20) |

### Task 2 — Shin Mingi (신민기): platform, auth, GitHub, management APIs

| Area | Scope |
|---|---|
| Foundation | Project skeleton, config/env, MySQL + SQLAlchemy + Alembic, error model (§7.1), sessions, CSRF, ownership checks, test fixtures |
| Auth | GitHub App user login, identity linking, logout, `/users/me` (#1–4) |
| GitHub integration | Installations, repo/branch listing, FastAPI detection, App setup callback, webhook + PR/RAG/bot status sync (#11, #12, #40, #41, §5.2) |
| RAG management | Name, cancel, list, detail, summary + `env_text`, document rename (#8, #9, #14, #17, #18, #20) |
| PR status | `GET /pull-requests/{id}` (#16) |
| Keys (read) | Key copy, usage (#22, #24) |
| Bots (CRUD) | Save, list, detail, delete (#26–28, #30) |
| Admin (DB side) | F-20 tables and migration, suspension checks in session and key auth, `last_used_at`, log clean-up, and the functions that change data (`app/moderation.py`) |
| Later | Dashboard, settings, account deletion (#5, #34–37) |
| Deploy | Dockerfile, compose (API + web + MySQL + proxy), auto deploy, server `.env` (F-17) |

### Handoffs between tasks

| What | From → To | Needed for |
|---|---|---|
| DB models + migrations for User, Rag, Document, Bot, PullRequest, ApiKey | Task 2 → Task 1 | Everything in Task 1. **Do this first.** Task 1 adds columns or tables through its own Alembic migrations |
| Auth dependency (`current_user`) + ownership helper | Task 2 → Task 1 | All Task 1 endpoints |
| GitHub installation-token helper (`get_installation_client(repo)`) | Task 2 → Task 1 | Committing files and opening PRs |
| PR job interface: `enqueue_pr(rag_id, type, ...)` → `pr_id`, and job state writes to `PullRequest` | Task 1 → Task 2 | `GET /pull-requests/{id}` and webhook status sync |
| Key lookup by hash (`verify_embed_key`) | Task 1 → Task 2 | Key copy endpoint |
| `env_text` builder rules (§9.3) | Task 1 → Task 2 | Summary endpoint |
| `GitHubPort` (`app/github_port.py`): `get_repo`, `branch_exists`, `find_fastapi_app`, `list_dir`; contract in its docstring | Task 2 implements → Task 1 uses | `PUT /rags/{id}/target`, PR job |
| `app.slugs.slugify` (RR romanization) and `keys.lock_rag` | Task 1 → Task 2 | `PATCH /rags/{id}` `suggested_branch` must use `slugify`; every write to a RAG's documents/bots/target/keys takes `lock_rag` first |
| `app/moderation.py` (F-20): `suspend_user(db, admin, user_id, reason)`, `unsuspend_user(db, admin, user_id)`, `revoke_key(db, admin, key_id, reason)`, `admin_delete_bot(db, admin, bot_id, with_data=False)`, `admin_delete_rag(db, admin, rag_id)` — each commits the change and its `AdminAction` together; `log_failure(factory, user_id, kind, target, code, message, rag_id=None)` — own session, never raises; it locks the RAG row, then the user row (`FOR SHARE`) before the insert, the order uploads use, or the foreign key checks can deadlock with a parallel upload and fail it. Import `app.documents.service` and `app.pipeline.job` only inside functions: both import this module | Task 2 → Task 1 | `/admin/*` management endpoints, upload and PR job failure paths. **Merge first** |

### Order

1. **Task 2:** foundation + DB models + auth. **Task 1, in parallel:** templates + renderer (no DB needed), tested on their own.
2. **Task 2:** GitHub integration. **Task 1:** document processing + RAG setup + keys.
3. **Task 1:** generation pipeline + OBot model servers. **Task 2:** management APIs + PR status + webhook.
4. Both: bots, admin, deploy, end-to-end test (sign in → upload → PR → merge → chat).

---

## 15. Development Workflow

**Each piece of work gets its own branch and reaches `main` through a reviewed PR.**

Every task follows the same sequence. Do not skip or reorder steps.

```
branch from latest main → implement + test → commit
  → pull origin/main → verify → push → open PR → code review → fix
  → pull origin/main again → merge → back to main
```

### 15.1 Branches

- **One feature = one branch = one PR.** Never develop two features on one branch, and never develop on `main`. A feature is one §6 item (`F-xx`) or one §13 / §14 work unit (e.g. templates, foundation).
- Always branch from the latest `main`.
- Names: `feat/t1-<topic>` (Task 1), `feat/t2-<topic>` (Task 2), `fix/<topic>`, `docs/<topic>`, `chore/<topic>`. When the branch implements a §6 feature, put its id in the topic: `feat/t2-f02-login`, `feat/t1-f05-documents`.
- Large features may be split into several branches (e.g. `feat/t1-f15-embed-server`, `feat/t1-f15-rate-limit`), each merged on its own.
- Implement only that branch's topic, inside your task's scope (§14). If you must touch the other task's modules, keep it minimal and explain why in the PR.
- Keep branches small and short-lived. The longer a branch lives, the more likely it conflicts. Start the next feature from `main` after the previous one merges, not from the unmerged branch.

```bash
git switch main && git pull origin main
git switch -c feat/t1-f05-documents
```

### 15.2 Commits: always commit a finished task

- Commit every completed task (one request / one feature) as one commit, not per file. Code, tests, and docs for that task go together. Never leave finished work uncommitted.
- Commit only after tests and lint pass. Stage files explicitly (`git add <file>`); never `git add .` with unrelated changes in the tree.
- Format: `<type>(<scope>): <summary>` — English, imperative, lowercase, no period.
  - type: `feat`, `fix`, `test`, `refactor`, `docs`, `chore`
  - scope: `db`, `auth`, `github`, `rags`, `documents`, `bots`, `keys`, `embed`, `llm`, `pipeline`, `templates`, `admin`, `deploy`, `spec`, `harness`
- Never commit `.env*` (except `.env.example`), `storage/`, or `.obot_cache/`.

```
feat(templates): add hybrid retriever and sql agent to obot_rag template
```

### 15.3 Sync with main: pull before every push and every merge

Bring the latest `main` into the branch so conflicts are resolved on the branch, never on `main`:

```bash
git fetch origin
git pull --no-rebase origin main
```

- Use a merge, not a rebase: the branch may already be pushed, and rewriting it would need a force push.
- On conflict: resolve each file by keeping both sides' intent (read the other task's change, do not just pick "ours"), run tests and lint, then `git commit` the merge with the default message.
- If the conflict is in the other task's modules (§14) and the right resolution is unclear, stop and ask.

### 15.4 Push: when the user asks to push or open a PR, always verify first

Push when the user asks to push or to open a PR. A request to open a PR also covers the re-pushes during §15.5–15.6 (review fixes, syncing with `main` before merge). After §15.3, run `bash scripts/verify.sh` and push only if every step passes:

1. Branch is not `main`.
2. No uncommitted changes.
3. `uv run ruff check .` and `uv run ruff format --check .` pass.
4. `uv run pytest -q` passes (exit 5, no tests collected, is allowed until the first tests land).
5. The diff against `origin/main` contains no `.env*` (except `.env.example`), `storage/`, or `.obot_cache/` files.
6. The branch contains the latest `origin/main` (§15.3 done).

Then check by hand: commits follow §15.2 and stay in scope; `git diff --stat origin/main...HEAD` shows no secrets or debug code.

```bash
git push -u origin <branch>
```

Never `--force` or `--no-verify`.

### 15.5 Pull requests: always with a code review

Open a PR when the user asks, after §15.4. Every PR gets a review from the `code-reviewer` agent, posted as a PR comment (GitHub does not allow approving your own PR).

- Fix every high-severity issue: commit the fix (§15.2), re-run §15.3–15.4, push, and re-run the review.
- Medium/low issues: fix them or explain in a PR comment why not.

PR body:

```markdown
## Task
Task 1 / Task 2 — <topic> (spec §14)

## Changes
- <one line per logical change>

## Acceptance criteria
- [ ] <the §6 ACs this PR covers>
- [ ] ruff and pytest pass

## Out-of-scope changes
- <or "None">
```

### 15.6 Merge: after the review passes

Once the latest review has no high-severity issue, merge without waiting to be asked:

1. Run §15.3 once more. If it brought in new commits, run `scripts/verify.sh` and push; if the new commits touch the same files as the PR, re-run the review.
2. Check: `gh pr checks <number>` shows every check passing (a repo with no checks yet reports none, which is fine), and `gh pr view <number> --json isDraft,mergeStateStatus` shows `isDraft: false` and `mergeStateStatus` `CLEAN` (or `HAS_HOOKS`). `UNKNOWN` means GitHub is still computing: wait a few seconds and query again. `BEHIND`/`DIRTY` → back to step 1; `UNSTABLE`/`BLOCKED` → fix the failing check or report why.
3. `gh pr merge <number> --merge`. Keep the branch.
4. `git switch main && git pull origin main`.

Never merge with failing checks, an unresolved high-severity issue, or a conflict.

---

## 16. CI/CD

**CI gates every PR; CD ships `main` to the single production server (F-17).** CI is implemented (`.github/workflows/ci.yml`). CD is a systemd timer on the server (§16.2); it runs once the units are installed there.

```
feature branch ──push──▶ PR ──▶ CI (lint · test · guard) ──▶ code review ──▶ merge to main
                                                                                 │
main ──▶ CI passes ──▶ SV timer sees the commit ──▶ build on SV ──▶ migrate + restart ──▶ health check
```

### 16.1 CI (implemented)

Runs on every PR to `main` and every push to `main`. Newer pushes to the same ref cancel older runs.

| Job | Steps | Fails when |
|---|---|---|
| `ruff` | `uv sync --locked`, `ruff check .`, `ruff format --check .` | lint/format errors, or `uv.lock` out of date |
| `pytest` | `uv sync --locked`, `pytest -q` | any test fails (no tests collected yet is allowed) |
| `guard` (PRs only) | forbidden-file check, branch-contains-main check, gitleaks over the PR's commits | `.env*` / `storage/` / `.obot_cache/` in the diff, branch behind `main`, or a secret found |

- CI runs `scripts/verify.sh` steps 3–6 plus a gitleaks scan (steps 1–2 only matter locally). Keep the two in step when either changes.
- Tests fake GitHub, Anthropic, the embedding model, and the LLM (§11), so CI needs no secrets.
- `pytest` runs on in-memory SQLite (`aiosqlite`, test-only). The same job starts a MySQL 8 service container and runs `alembic upgrade head` → `downgrade base` → `upgrade head` on the empty database, so every migration is proven on MySQL before merge. A test also checks that the migration chain matches the models, and `tests/test_mysql_concurrency.py` runs races against that MySQL (`OBOT_TEST_MYSQL_URL`).
- Repo setting (admin): protect `main` — require a PR and the `ruff`, `pytest`, `guard` checks; block direct pushes and force pushes.

### 16.2 CD (decided 2026-12-23; replaces the GHCR + self-hosted runner design of 2026-12-10)

Every merge to `main` deploys automatically (no manual approval, no staging). **The server polls; GitHub never connects to it and no Actions runner is installed on it.** Both repos are public, and a self-hosted runner could be made to run a pull request's code on the production server.

- `deploy/obot-server-deploy.timer` runs `scripts/auto-deploy.sh` every 2 minutes. It does nothing unless `origin/main` has a new commit whose CI run (push event) concluded `success`.
- It fast-forwards the server checkout to that commit, builds the `api` image on the server, runs `docker compose up -d` (`migrate` first), recreates the proxy when `deploy/nginx.conf.template` changed, and polls `/api/v1/health`.
- A failed build leaves the running version. An unhealthy deploy goes back to the previous image (`obot-server:rollback-auto`), checkout, compose file and proxy config, without a down-migration, so migrations must be backward compatible with the previous release. A failed commit is not retried until the next commit or `auto-deploy.sh --force`.
- It waits while the server has less than `MIN_FREE_MB` (default 700) of free memory, so a build does not get a model server killed.
- The web client deploys separately, from Obot-client's own timer. The two auto deploys and the manual `scripts/deploy.sh` share one lock file (`~/obot/.auto-deploy-web.lock`), so they never overlap.
- A bad merge that passes the health check is fixed by a revert PR, never by pushing to `main`. The revert keeps applied migration files, the models that match them and the code that uses those tables (for F-20: `FailureLog`, `AdminAction` and the failure log clean-up): `alembic upgrade head` fails when the database is at a revision the code no longer has.
- An API restart cuts off running jobs (the startup sweep marks them), so each deploy that changes the image does too.
- The model servers run natively and are not deployed by CD.

Secrets: production secrets live only in the server `.env` and `db.env` (F-17). GitHub holds no server credentials, and the CI lookup uses the public API without a token.

### 16.3 Ownership

- CI workflow and `verify.sh`: shared; change through a `chore/` PR.
- Dockerfiles, compose, auto deploy script and its timer: Task 2 (§14 Deploy). `GET /health`: Task 2 (foundation).
