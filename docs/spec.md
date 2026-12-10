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
- **LLM keys never reach OBot.** Answer generation runs inside the user's service with the user's own LLM key.
- **Minimal footprint on user code.** The only edits to existing user files are 2 router lines in the FastAPI app file plus dependency additions. If no FastAPI app is found, user code is not touched at all.
- **The only outbound call from the generated chatbot is embedding** (when the OBot embedding mode is used).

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
| **Answer LLM** | LLM used by the generated code to answer. One of Claude (`ANTHROPIC_API_KEY`), GPT (`OPENAI_API_KEY`), OBot LLM (`OBOT_LLM_KEY`). |
| **Target** | Repo + base branch (receives the PR) + head branch (OBot creates it) + `auto_router` flag. |
| **Change PR** | A PR that syncs document add/replace/delete/rename to the repo (`type: update`). |
| **Bot PR** | A PR that only adds/updates bot prompt files (`type: bot`). |
| **slug** | URL/branch-safe identifier: lowercase ASCII letters, digits, hyphens. |

---

## 3. Tech Stack

> **Proposed defaults — confirm before Phase 1.** Agents must not swap these without approval.

| Area | Choice |
|---|---|
| Language | Python 3.12 |
| Package manager | `uv` |
| Web framework | FastAPI + Pydantic v2 |
| DB | PostgreSQL, SQLAlchemy 2.x (async), Alembic migrations |
| Background jobs | Async job runner for PR creation and document parsing (e.g. `arq` + Redis). Jobs must survive the browser closing. |
| GitHub | GitHub OAuth App (login, `read:user`) + GitHub App (repo access) via `httpx` |
| AI | Anthropic SDK, Claude Sonnet (prompt drafting, RAG config generation) |
| Embedding | OBot-hosted embedding model behind an OpenAI-compatible API (model: **TBD**) |
| Tests | `pytest`, `pytest-asyncio`, `httpx.AsyncClient` |
| Lint/format | `ruff` |
| Deploy | Docker, single server (SV) hosting web + embedding server; all production secrets in server `.env` |

---

## 4. Users, Auth & Permissions

### 4.1 Roles

| Role | Access |
|---|---|
| Anonymous | Landing page, login endpoints, `GET /obot/health` (generated code) |
| `user` | Everything under their own account |
| `admin` | `user` + `/admin/*` |
| OBot key holder | `POST /embed/v1/embeddings` only (Bearer `OBOT_EMBED_KEY`) |

### 4.2 Authentication

- **Login:** GitHub OAuth, scope `read:user` only (name + avatar). **No repo scope at login.**
- **Repo access:** separate **GitHub App** installation; the user chooses which repos to grant. Required App permissions (**TBD to confirm**): `contents: write`, `pull_requests: write`, `metadata: read`.
- **Session:** server-side session, delivered as an HttpOnly, Secure, SameSite cookie. `state` param required on OAuth to prevent CSRF.
- **First login:** create the account, set `is_new=true`, redirect to `/welcome`. Returning users → `/`.
- **DataGSM login:** button exists in the design. **Not MVP; account-linking with GitHub TBD** (PRs require a GitHub link).

### 4.3 Ownership rule

Every RAG, document, bot, PR, and key belongs to exactly one user. Any access to another user's resource returns **404** (do not leak existence). Writing to a repo the GitHub App cannot write to returns **403**.

---

## 5. Domain Model

### 5.1 Entities

```
User 1─* Rag 1─* Document
User 1─* Bot  *─1 Rag        (Bot.doc_ids ⊆ Rag.documents)
Rag  1─* PullRequest
Rag  1─0..1 ApiKey (active) ; ApiKey 1─* UsageRecord
User 1─* GithubInstallation
User 1─1 UserSettings
```

| Entity | Key fields |
|---|---|
| **User** | `user_id`, `github_id`, `github_login`, `name`, `avatar_url`, `role` (`user`/`admin`), `is_new`, `created_at` |
| **Rag** | `rag_id`, `user_id`, `name` (Korean allowed, unique per user), `status`, `embedding_mode`, `embedding_provider?`, `embedding_model?`, `target {repo, base_branch, head_branch, auto_router}?`, `pending_changes` (derived), `created_at`, `updated_at` |
| **Document** | `doc_id`, `rag_id`, `name` (display), `slug` (immutable), `filename`, `format` (`json`/`jsonl`/`csv`), `records`, `fields`, `status`, `progress`, `changed` (replaced/renamed since last merged PR), `error?`, raw file storage ref |
| **Bot** | `bot_id`, `user_id`, `rag_id`, `name`, `slug`, `doc_ids[]`, `role`, `tone`, `language`, `system_prompt`, `status`, `pr_number?`, `updated_at` |
| **PullRequest** | `pr_id`, `rag_id`, `type` (`create`/`update`/`bot`), `bot_id?`, `status`, `number?`, `url?`, `branch`, `progress {step, done, total}`, `files[]`, `mergeable?`, `error?` |
| **ApiKey** | `key_id`, `rag_id`, `env_name` (`OBOT_EMBED_KEY`), `prefix`, encrypted key value, `created_at`, `revoked_at?` |
| **UsageRecord** | `key_id`, date, `requests`, `tokens` |
| **GithubInstallation** | `installation_id`, `user_id`, `account`, `repo_count` |
| **UserSettings** | `default_embedding`, `default_llm`, `pr_branch`, `theme` |

### 5.2 State machines

**RAG `status`:** `draft` → `pr_open` → `merged`; `merged` → `changes_pending` (documents changed after merge) → `pr_open` → `merged`; any → `failed` on PR failure (retryable).

**PR `status`:** `creating` → `open` → `merged` | `closed`; `creating` → `failed`.
PR progress steps (in order, `total = 4`):
1. `organize_documents` — parse/normalize documents
2. `build_index` — build the search index
3. `commit_branch` — commit files to the head branch
4. `open_pr` — open the PR

**Document `status`:** `processing` (with `progress` 0–100) → `ok` | `error`.

**Bot `status`:** `draft` (new, waiting for PR) → `pr_open` → `merged`; `merged` → `modified` (edited, waiting for PR) → `pr_open` → `merged`.

**Embedding mode:** `obot` | `user`.

PR/bot/RAG statuses must be kept in sync with GitHub (merged/closed). Mechanism (webhook vs polling) — **use GitHub App webhooks** (`pull_request` events) as the default.

### 5.3 Naming & slug rules

| Thing | Display name | Machine id |
|---|---|---|
| RAG | Korean allowed (e.g. `상품 안내`), unique per user → 409 on duplicate | Branch: `obot/{romanized-name}` (e.g. `obot/sangpum-annae`) |
| Document | Korean allowed, editable anytime | `slug` from the **first uploaded filename** (e.g. `products.csv` → `products`). **Never changes**, even on replace/rename. |
| Bot | Korean allowed | `slug` auto-suggested from name, user-editable (e.g. `쇼핑 도우미` → `shopping`) |

- Slug charset: `^[a-z0-9]+(-[a-z0-9]+)*$`. Normalize: lowercase, strip extension, non-alnum → `-`, collapse/trim hyphens. If empty after normalization, fall back to `doc-{n}`.
- Romanization of Korean for branch names: Revised Romanization of Korean.
- **Slug uniqueness:** document slugs must be unique **per target repo** (all RAGs targeting the same repo share `/obot/rag/{slug}/chat`). Same for bot slugs. Check at upload and at PR creation; on conflict return 409.
- ⚠️ **TBD:** the "add document" dialog says "document name is used in the chatbot API URL". Current rule = slug from filename. Confirm.

---

## 6. Features

Each feature has an ID, MVP flag, and acceptance criteria (AC). Agents should implement and test against the AC.
MVP: ✅ = MVP, ⏳ = later, ❌ = not in MVP.

### F-01 Landing page ✅
Static content served by the web client. Server: no work beyond auth endpoints.

### F-02 GitHub login ✅
- AC1: `GET /auth/github/login` redirects to GitHub with scope `read:user` and a random `state` stored server-side.
- AC2: Callback with invalid/missing `state` or `code` → 400, no session.
- AC3: First login creates a User with `is_new=true` and redirects to `/welcome`; returning user redirects to `/`.
- AC4: Logout deletes the session (204). RAGs and bots remain.

### F-03 Main & welcome ✅ (stats ⏳)
- Top menu: Home · My Data (RAGs) · Bots · Settings.
- Welcome checklist "3 steps to your first chatbot": create RAG → create bot → merge PR. Dismissable ("나중에 할게요").
- ⏳ `GET /dashboard/summary` (counts, onboarding flags, recent PRs).

### F-04 RAG wizard ① — embedding ✅
- `POST /rags` creates a `draft` RAG with the chosen mode. If `obot`, issue an OBot embed key immediately.
- `user` mode stores provider + model only — **never** a key value.
- `PUT /rags/{id}/embedding` changes the mode (draft only). Changing mode marks the index for rebuild; `obot → user` revokes the OBot key.
- Cancel at any step (1–4): `DELETE /rags/{id}` deletes the draft, its documents, and its key. Non-draft → 409.
- AC: user mode request body containing a key field is rejected with 400.

### F-05 RAG wizard ② — name & documents ✅
- `PATCH /rags/{id}` sets the RAG name; returns `suggested_branch`. Duplicate name for the same user → 409.
- `POST /rags/{id}/documents` (multipart `files[]`, optional `names[]`): one file = one document.
  - Accept **JSON, JSONL, CSV only**. Others → per-file `status: error`, `code: INVALID_FILE`.
  - Partial failure still returns **200** with per-document status.
  - Large files parse asynchronously: `status: processing` + `progress`; client polls `GET /rags/{id}`.
  - On success report `records` and `fields`.
- Wizard cannot proceed while any document is `processing` or `error` (enforced at PR creation: 400).
- File size / record limits: **TBD** (currently reviewing up to ~150 MB). Exceeding → 413 `FILE_TOO_LARGE`.
- RAG generation must instruct the LLM to build a RAG configuration suited to each document's type/shape (see §8).

### F-06 RAG wizard ③ — repo & branch ✅
- `GET /github/repos` lists repos accessible through the user's GitHub App installations: `full_name`, `default_branch`, `private`, `language`, `fastapi_app` (path or `null`), `pushed_at`, `recently_used`. Recently used first. Supports `page`, `q`. No repos → `repos: []` + `install_url`.
- FastAPI detection: find the file that instantiates `FastAPI()` (e.g. `app/main.py`). `null` if not found.
- `GET /github/repos/{owner}/{repo}/branches` lists branches.
- `PUT /rags/{id}/target` saves `repo`, `base_branch`, `head_branch` (default `obot/{romanized-name}`), `auto_router`.
  - If `fastapi_app` is `null`, force `auto_router=false` (PR contains only `obot_rag/` + dependencies; user adds the 2 lines manually).
  - No write permission → 403.

### F-07 RAG wizard ④ — summary, env, PR ✅
- `GET /rags/{id}/summary` returns the summary and `env_text` for "copy all":
  - `obot` mode: `OBOT_EMBED_KEY=<full value>`; `user` mode: embedding key left blank.
  - Answer LLM key **names only**: `ANTHROPIC_API_KEY=`, `OPENAI_API_KEY=`, `OBOT_LLM_KEY=` (user fills one).
- `POST /rags/{id}/pull-requests` with `{"type":"create"}` → 202 `{pr_id, status:"creating"}`. Async; keeps running if the browser closes. Typical duration ~30 s.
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
- Delete: `DELETE /rags/{id}/documents/{doc_id}` → 204.
- Any of the above on a merged RAG sets RAG `status = changes_pending` and increments `pending_changes`.
- "Send change PR": `POST /rags/{id}/pull-requests {"type":"update"}`. `.env` does not change.
- `GET /rags/{id}` lists documents with `endpoint: /obot/rag/{slug}/chat`.

### F-10 API key management ✅ (usage ⏳)
- `GET /rags/{id}/api-key` returns the full key for copying. Not `obot` mode → 404.
- `POST /rags/{id}/api-key/rotate`: issue new key, **revoke old key immediately**, return the full new key once in the response plus `revoked_key_prefix`.
- Keys must be stored **encrypted (reversible)**, not hashed, because users can re-copy them. (**TBD confirm**; see §12.)
- ⏳ `GET /rags/{id}/api-key/usage?from&to`.

### F-11 Bot builder ① — input ✅
- Inputs: name (Korean allowed), RAG, documents within that RAG, role (free text), tone (`friendly` | `polite` | `concise`), language (e.g. `ko`).
- If the user has no RAG, client shows "create RAG" — server returns empty lists normally.

### F-12 Bot builder ② — prompt draft & save ✅
- `POST /bots/prompt-draft`: Claude Sonnet turns the inputs into a system prompt (~10 s). "Regenerate" calls the same endpoint.
- `POST /bots` saves the bot with `status: draft`. Saved bots are included in the linked RAG's **next** PR.
- `doc_ids` must belong to `rag_id` → else 400.

### F-13 Bot list & edit ✅ (delete ❌)
- `GET /bots`: per bot — RAG name, document names, endpoint `/obot/bots/{slug}/chat`, status, `pr_number`, plus `pending_count` (bots not yet sent to the repo).
- `PATCH /bots/{id}` (partial: name, doc_ids, role, tone, language, system_prompt) → `status: modified`.
- "Send PR": `POST /rags/{rag_id}/pull-requests {"type":"bot","bot_id":...}` — branch `obot/bot-{bot_slug}`, changes **only** the bot prompt file. `.env` unchanged.
- ❌ `DELETE /bots/{id}`: deletes from OBot only; code already in the repo remains.

### F-14 Generated PR ✅
See §9 for the exact file set and rules.

### F-15 OBot embedding API ✅
- `POST /embed/v1/embeddings`, **OpenAI-compatible** request/response, so generated code can switch between OBot and user embeddings by changing only `base_url`.
- Auth: `Authorization: Bearer {OBOT_EMBED_KEY}`. Missing/invalid/revoked → 401. Over limit → 429.
- Usage (requests, tokens) aggregated per key per day.

### F-16 Admin dashboard ✅
- `GET /admin/stats?period=7d|30d|all`: users, rags, documents, bots, pull_requests, embedding_tokens.
- `GET /admin/recent?limit`: recent RAGs (user, document count, mode) and bots (user, RAG name).
- Non-admin → 403.

### F-17 Deployment ✅
- Single server (SV), Docker. Web API + embedding server on the same host.
- All production secrets via server `.env` only. Never committed.

### F-18 Settings ❌
- Profile, logout, GitHub installations (`GET /github/installations`), defaults (embedding, answer LLM, PR branch name `obot/setup`), theme, account deletion (`DELETE /users/me` with `{"confirm":"삭제"}` → deletes RAGs, documents, bots, keys; merged code in repos remains).

---

## 7. API Reference (OBot Server)

### 7.1 Conventions

- Base path: none (paths below are absolute). JSON in/out unless multipart is stated.
- Auth: session cookie unless stated otherwise.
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
| 401 | `UNAUTHORIZED` | No/invalid session or embed key |
| 403 | `FORBIDDEN` | Not admin, no repo write permission |
| 404 | `NOT_FOUND` | Missing or not owned |
| 409 | `CONFLICT` / `BRANCH_EXISTS` | PR in progress, duplicate name/slug, branch exists, non-draft cancel |
| 413 | `FILE_TOO_LARGE` | Upload over limit |
| 422 | `INVALID_FILE` | Unsupported/unparseable file |
| 429 | `RATE_LIMITED` | Rate/usage limit |
| 502 | `GITHUB_ERROR` / `LLM_ERROR` | Upstream failure |

### 7.2 Endpoint index

Owner: **M** = Shin Mingi, **G** = Lee Geonwoo.

| # | Method | Path | Feature | Auth | MVP | Owner |
|---|---|---|---|---|:-:|:-:|
| 1 | GET | `/auth/github/login` | F-02 | public | ✅ | M |
| 2 | GET | `/auth/github/callback` | F-02 | public | ✅ | M |
| 3 | POST | `/auth/logout` | F-02 | user | ✅ | M |
| 4 | GET | `/users/me` | F-02 | user | ✅ | M |
| 5 | GET | `/dashboard/summary` | F-03 | user | ⏳ | M |
| 6 | POST | `/rags` | F-04 | user | ✅ | G |
| 7 | PUT | `/rags/{rag_id}/embedding` | F-04 | user | ✅ | G |
| 8 | DELETE | `/rags/{rag_id}` | F-04 | user | ✅ | M |
| 9 | PATCH | `/rags/{rag_id}` | F-05 | user | ✅ | M |
| 10 | POST | `/rags/{rag_id}/documents` | F-05, F-09 | user | ✅ | G |
| 11 | GET | `/github/repos` | F-06 | user | ✅ | M |
| 12 | GET | `/github/repos/{owner}/{repo}/branches` | F-06 | user | ✅ | M |
| 13 | PUT | `/rags/{rag_id}/target` | F-06 | user | ✅ | G |
| 14 | GET | `/rags/{rag_id}/summary` | F-07 | user | ✅ | M |
| 15 | POST | `/rags/{rag_id}/pull-requests` | F-07, F-09, F-13 | user | ✅ | G |
| 16 | GET | `/pull-requests/{pr_id}` | F-07 | user | ✅ | M |
| 17 | GET | `/rags` | F-08 | user | ✅ | M |
| 18 | GET | `/rags/{rag_id}` | F-09 | user | ✅ | M |
| 19 | PUT | `/rags/{rag_id}/documents/{doc_id}` | F-09 | user | ✅ | G |
| 20 | PATCH | `/rags/{rag_id}/documents/{doc_id}` | F-09 | user | ✅ | M |
| 21 | DELETE | `/rags/{rag_id}/documents/{doc_id}` | F-09 | user | ✅ | G |
| 22 | GET | `/rags/{rag_id}/api-key` | F-10 | user | ✅ | M |
| 23 | POST | `/rags/{rag_id}/api-key/rotate` | F-10 | user | ✅ | G |
| 24 | GET | `/rags/{rag_id}/api-key/usage` | F-10 | user | ⏳ | M |
| 25 | POST | `/bots/prompt-draft` | F-12 | user | ✅ | G |
| 26 | POST | `/bots` | F-12 | user | ✅ | M |
| 27 | GET | `/bots` | F-13 | user | ✅ | M |
| 28 | GET | `/bots/{bot_id}` | F-13 | user | ✅ | M |
| 29 | PATCH | `/bots/{bot_id}` | F-13 | user | ✅ | G |
| 30 | DELETE | `/bots/{bot_id}` | F-13 | user | ❌ | M |
| 31 | GET | `/admin/stats` | F-16 | admin | ✅ | G |
| 32 | GET | `/admin/recent` | F-16 | admin | ✅ | G |
| 33 | POST | `/embed/v1/embeddings` | F-15 | embed key | ✅ | G |
| 34 | GET | `/github/installations` | F-18 | user | ❌ | M |
| 35 | GET | `/users/me/settings` | F-18 | user | ❌ | M |
| 36 | PATCH | `/users/me/settings` | F-18 | user | ❌ | M |
| 37 | DELETE | `/users/me` | F-18 | user | ❌ | M |
| 38 | GET | `/auth/datagsm/login` | F-02 | public | ❌ | M |
| 39 | GET | `/auth/datagsm/callback` | F-02 | public | ❌ | M |

### 7.3 Endpoint details

#### Auth & user

**`GET /auth/github/login`** → `302` to GitHub (scope `read:user`).

**`GET /auth/github/callback?code&state`** → verify `code`/`state`, create session. `302 /welcome` (new user) or `302 /` + `Set-Cookie`.

**`POST /auth/logout`** → `204`.

**`GET /users/me`**
```json
{"user_id":"u_1","github_login":"lkw-k","name":"...","avatar_url":"...","role":"user","is_new":true}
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
409 on duplicate name.

**`DELETE /rags/{rag_id}`** — draft only → `204`; else 409.

**`POST /rags/{rag_id}/documents`** — multipart `files[]`, `names[]` (optional; default = filename). Always `200` with per-document results:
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
`200` echoes the request (with `auto_router` forced to `false` if no FastAPI app). 403 if no write permission.

**`GET /rags/{rag_id}/summary`**
```json
{"name":"상품 안내",
 "documents":[{"name":"상품 목록","filename":"products.csv","records":128}],
 "embedding_mode":"obot",
 "target":{"repo":"acme/shop-api","base_branch":"main","head_branch":"obot/sangpum-annae","auto_router":true},
 "env_text":"OBOT_EMBED_KEY=obk_live_xxxx\nANTHROPIC_API_KEY=\nOPENAI_API_KEY=\nOBOT_LLM_KEY="}
```

#### Pull requests

**`POST /rags/{rag_id}/pull-requests`**
```json
// request (one of)
{"type":"create"}
{"type":"update"}
{"type":"bot","bot_id":"bot_5"}
{"type":"create","head_branch":"obot/sangpum-annae-2"}   // retry after BRANCH_EXISTS
// 202
{"pr_id":"pr_31","status":"creating"}
// 409 BRANCH_EXISTS
{"error":{"code":"BRANCH_EXISTS","message":"...","suggested_branch":"obot/sangpum-annae-2"}}
```

**`GET /pull-requests/{pr_id}`**
```json
{"pr_id":"pr_31","status":"open","number":12,
 "url":"https://github.com/acme/shop-api/pull/12","branch":"obot/sangpum-annae",
 "progress":{"step":"open_pr","done":4,"total":4},
 "files":[{"path":"obot_rag/data/config.json","kind":"generated"},{"path":".env.example","kind":"env_names"}],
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

**`GET /rags/{rag_id}/api-key`** (404 if not `obot` mode)
```json
{"env_name":"OBOT_EMBED_KEY","key":"obk_live_xxxx","created_at":"2026-12-10T07:00:00Z"}
```

**`POST /rags/{rag_id}/api-key/rotate`**
```json
{"key":"obk_live_yyyy","revoked_key_prefix":"obk_live_xx"}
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

**`PATCH /bots/{bot_id}`** — partial update; `200` returns the bot detail; sets `status: modified`.

**`DELETE /bots/{bot_id}`** ❌ → `204`.

#### Admin

**`GET /admin/stats?period=7d|30d|all`**
```json
{"period":"30d","users":120,"rags":85,"documents":240,"bots":60,"pull_requests":95,"embedding_tokens":812000}
```

**`GET /admin/recent?limit`**
```json
{"rags":[{"name":"상품 안내","user":"lkw-k","document_count":3,"embedding_mode":"obot","created_at":"..."}],
 "bots":[{"name":"쇼핑 도우미","user":"lkw-k","rag_name":"상품 안내","created_at":"..."}]}
```

#### Embedding

**`POST /embed/v1/embeddings`** — Header `Authorization: Bearer {OBOT_EMBED_KEY}`
```json
// request
{"model":"obot-embed","input":["질문 텍스트"]}
// 200
{"object":"list","data":[{"index":0,"embedding":[0.012,-0.034]}],"model":"obot-embed","usage":{"total_tokens":12}}
```

#### Settings ❌

**`GET /github/installations`**
```json
{"installations":[{"account":"acme","repo_count":3}],"install_url":"https://github.com/apps/obot/installations/new"}
```
**`GET /users/me/settings`** / **`PATCH /users/me/settings`** (partial)
```json
{"default_embedding":"obot","default_llm":"claude","pr_branch":"obot/setup","theme":"dark"}
```
**`DELETE /users/me`** — body `{"confirm":"삭제"}` → `204`.

---

## 8. RAG Generation Pipeline

Runs as a background job for every PR (`create` / `update`; `bot` skips steps 1–2).

1. **organize_documents** — parse each document into records.
   - JSON: top-level array of objects, or an object containing one array of objects. Otherwise `INVALID_FILE`.
   - JSONL: one JSON object per line; blank lines ignored; any invalid line → `INVALID_FILE` with line number.
   - CSV: header row required; UTF-8 (BOM tolerated).
   - Compute `records`, `fields` (union of keys/columns).
   - Ask Claude Sonnet to produce a per-document RAG config based on the document's shape (which fields to embed as text, which are numeric/filterable, ID field, display fields). Output written to `obot_rag/data/config.json`; auto-generated answer prompt to `obot_rag/data/prompt.md`.
2. **build_index** — record-level chunks (1 record = 1 retrieval unit; very long text fields may be split, keeping the record ID).
   - `obot` mode: OBot embeds the records with its own model and builds the index during the PR job.
   - `user` mode: OBot cannot embed (no key) → generated code embeds at service startup. **TBD confirm.**
3. **commit_branch** — create head branch from base, commit all files in one commit.
4. **open_pr** — open the PR with a description: what was added, keys to set in `.env`, next steps (set keys → review & merge → call the chatbot).

Rules:
- Cache normalized records and index per document content hash; reuse on retry.
- Never write any key value into any committed file.
- Only one in-progress PR per RAG.

### 8.1 Retrieval behavior required in generated code

- **Hybrid search:** keyword (e.g. BM25) + semantic (embedding) combined.
- **Aggregate questions** ("what's the most expensive item?") are answered by computing over the **full** document data (from `config.json` numeric fields), not just top-k chunks.
- Answers include `sources` (document filename, record id, score).

---

## 9. Generated PR Contents

| Path | Kind | Notes |
|---|---|---|
| `obot_rag/` | template | Fixed template code (router, retriever, LLM adapters, loader). Versioned in this repo. |
| `obot_rag/data/config.json` | generated | Per-document config from §8 |
| `obot_rag/data/prompt.md` | generated | Auto-generated base answer prompt |
| `obot_rag/data/...` | generated | Normalized records / index artifacts (format **TBD**) |
| `obot_rag/bots/{bot_slug}.md` | bot | One file per bot: system prompt + selected doc slugs |
| `.env.example` | env_names | Key **names** only |
| `app/main.py` (detected path) | router | Exactly 2 lines (import + `include_router`) when `auto_router=true` |
| dependency file (`pyproject.toml` / `requirements.txt`) | dependency | Add required packages only |

- Bot PRs change only `obot_rag/bots/{bot_slug}.md`.
- Change PRs update only affected documents' data, config, and prompt.

### 9.1 Runtime API exposed by generated code (in the user's service)

| Method | Path | Body / Response |
|---|---|---|
| POST | `/obot/rag/{doc_slug}/chat` | Req `{"message":"환불 규정 알려줘","history":[{"role":"user","content":"..."}],"top_k":5}` → `{"answer":"...","sources":[{"document":"faq.csv","record_id":"12","score":0.83}]}` |
| POST | `/obot/bots/{bot_slug}/chat` | Same as above; uses bot system prompt + bot's documents |
| GET | `/obot/health` | `{"status":"ok","embedding_key":true,"llm":"claude","rags":["products","faq","shipping"],"bots":["shopping"]}` (public) |

Auth on chat endpoints is decided by the user's service.

### 9.2 User service `.env`

| Var | Required | Notes |
|---|:-:|---|
| `OBOT_EMBED_KEY` | when `obot` mode | Per-RAG key `obk_live_...`, filled in by the summary step |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `OBOT_LLM_KEY` | one of | Answer LLM. Claude/GPT keys are never sent to OBot. |
| `OBOT_LLM_MODEL` | optional | Model name |
| (user embedding key) | when `user` mode | Supported providers & var names **TBD** |

The generated code picks the answer LLM by which key is set.

---

## 10. Security Requirements

- No key value (OBot or user) in any PR, log line, error message, or analytics event. Log key **prefixes** only.
- OBot embed keys: high-entropy random, `obk_live_` prefix, stored encrypted at rest (key from server env); constant-time comparison on verify; revoked keys rejected immediately.
- `user` embedding mode: the API must reject any key field.
- GitHub App installation tokens: short-lived, never persisted beyond expiry.
- Ownership checks on every resource (404 for non-owned).
- Uploaded files: enforce size limit before full read; parse with safe parsers only; never execute content.
- OAuth `state` verification; session cookies HttpOnly + Secure + SameSite.
- Rate-limit the embedding API per key (429).

---

## 11. Non-Functional Requirements

- PR job: typical ~30 s; survives client disconnect; idempotent retries.
- Prompt draft: typical ~10 s.
- Document parsing streams progress for large files.
- All endpoints have Pydantic request/response models; OpenAPI auto-docs must match §7.
- Test coverage: every AC in §6 has at least one test. External services (GitHub, Anthropic, embedding model) are mocked in tests.

---

## 12. Open Questions (TBD — ask before implementing)

1. **File limits:** max file size and record count (reviewing up to ~150 MB).
2. **User-mode embedding timing:** confirm generated code embeds at service startup.
3. **Key storage:** confirm reversible encryption (needed for re-copy) vs hash.
4. **OBot LLM:** confirmed as the 3rd answer-LLM option (`OBOT_LLM_KEY`). Still open: OpenAI-compatible `/chat/completions` next to the embedding API? Same key as `OBOT_EMBED_KEY` or separate? Free tier / usage limits?
5. **GitHub App permissions:** confirm `contents: write`, `pull_requests: write`, `metadata: read`.
6. **DataGSM login:** MVP or not; how to link to a GitHub account.
7. **Embed key unit:** RAG detail screen shows per-RAG key (`obk_live_...`); settings screen shows per-account "OBot embedding token" (`obot_...`). **This spec uses per-RAG keys.** Unify.
8. **PR branch default:** settings `pr_branch` (`obot/setup`) vs wizard default `obot/{romanized-name}` — use the setting as a prefix?
9. **Slug source:** filename vs document name (see §5.3).
10. **Slug collisions:** confirm repo-level uniqueness check for document and bot slugs.
11. **User embedding providers:** settings defaults mention Voyage; spec assumes OpenAI-compatible `base_url`. Final provider list + env var names.
12. **Index artifact format** committed under `obot_rag/data/`.
13. **OBot embedding model** choice.

### 12.1 README inconsistencies to fix

The current `README.md` predates this spec:
- Env vars: README uses `OBOTIMBEKEY`, `OBOT_LLM_PROVIDER`, `OBOT_LLM_API_KEY`. Spec uses `OBOT_EMBED_KEY` + one of `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `OBOT_LLM_KEY` (+ optional `OBOT_LLM_MODEL`).
- Chat path: README uses `/obot/rags/{rag_name}/chat`. Spec uses `/obot/rag/{doc_slug}/chat` (per document).
- Wizard order: README lists "upload → embedding"; spec is "embedding → upload".
- Roadmap lists GitHub App as future; spec uses GitHub App in MVP.

---

## 13. Suggested Build Order

1. **Foundation** — project skeleton, config, DB + migrations, error model (§7.1), auth (F-02), `/users/me`.
2. **RAG core** — F-04, F-05 (parsers + async parsing), F-08, F-09 CRUD.
3. **GitHub** — App installation, repo/branch listing, FastAPI detection, target (F-06).
4. **Keys & embedding** — F-10, F-15.
5. **Generation & PR** — template `obot_rag/`, pipeline §8, PR job + polling (F-07, F-14), webhooks for status sync.
6. **Bots** — F-11 → F-13, bot PRs.
7. **Admin & deploy** — F-16, F-17.
8. Later — ⏳ and ❌ items.
