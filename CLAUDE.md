# OBot Server

OBot turns a user's JSON / JSONL / CSV documents into a RAG chatbot and delivers it to their FastAPI repo as a GitHub Pull Request.
This repo is the backend: web API, GitHub App integration, document processing, generation pipeline, OBot embedding/LLM APIs.
Stack: Python 3.12, uv, FastAPI, Pydantic v2, MySQL 8 (SQLAlchemy 2 async + Alembic), Jinja2, pytest, ruff.
Models: Claude Sonnet fills template slots · Qwen3-Embedding-4B (`obot-embed-v1`) · gemma-4-26b-a4b-it (OBot LLM).

## Spec

`docs/spec.md` is the source of truth. If code and spec disagree, update the spec first (with the user's OK), then the code.
If the spec is silent or says **TBD**, stop and ask — do not invent behavior.
Do not read the whole spec. Grep the heading (`grep -n "^##" docs/spec.md`) and read only the section you need.

| Task | Section |
|---|---|
| Product, components, glossary | §1, §2 |
| Stack, MySQL rules | §3 |
| Auth, sessions, CSRF, GitHub App, DataGSM | §4 |
| Entities, state machines, slug rules | §5 |
| Features + acceptance criteria | §6 |
| API conventions, endpoint list, request/response | §7 |
| Templates + Claude fill, pipeline, retrieval | §8 |
| Generated PR files, index format, runtime API, user `.env` | §9 |
| Security / non-functional | §10, §11 |
| Decisions + open questions | §12 |
| Build order | §13 |
| **Task 1 / Task 2 split, handoffs** | §14 |
| Branch / commit / push / PR | §15 |

## Core rules

- Work only inside your task's scope (§14). The branch prefix says which: `feat/t1-*` = Task 1, `feat/t2-*` = Task 2. Touching the other task's modules needs a note in the PR.
- Every feature is done when its acceptance criteria in §6 have tests.
- Claude fills template **slots with data only** — it never writes code files. All generated code comes from `templates/obot_rag/fixed/` (§8).
- No key value (OBot keys, user keys, GitHub tokens) in commits, PRs, logs, or error messages. Log key prefixes only.
- Tests use fakes for GitHub, Anthropic, the embedding model, and the LLM — no network, no model downloads.
- SQL safety: generated Text-to-SQL runs with `set_authorizer` (SELECT/READ/FUNCTION only) — never keyword matching.
- MySQL: `utf8mb4`, JSON columns for structured fields, binary collation for slugs; files never stored in MySQL (§3).
- No RAG frameworks (LangChain, LlamaIndex, …).
- Commit messages: English, `<type>(<scope>): <summary>` (§15). This overrides any global rule about commit language.
- Push, open PRs, or merge only when the user explicitly asks.

## Commands

```bash
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
bash scripts/verify.sh          # pre-push checks (§15.3)
```

## Harness

- Plugin: **Superpowers** is enabled in `.claude/settings.json`. Each developer installs it once: `/plugin install superpowers@claude-plugins-official`. Use its skills for brainstorming, planning, TDD, and debugging.
- Project skills: `commit` (§15.2), `push` (§15.3), `pr` (§15.4, runs the `code-reviewer` agent), `test`, `write-test`, `review-diff`, `refactor-safely`, `security-checklist`, `api-design`, `docker`, `handle-feedback`, `resolve-reviews`, `find-skill`.
- Agents: `code-reviewer`, `contradiction-finder`, `doc-polisher`, `prompt-polisher`, `web-researcher`.
- Hooks (`.claude/hooks/`, need `jq`): block irreversible commands (force push, `reset --hard`, …) and secrets in files or printed from `.env`.
- `.agents/` and `.codex/` hold the same harness for Codex; they are maintained separately from `.claude/`.
