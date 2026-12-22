# OBot Server

OBot turns a user's JSON / JSONL / CSV documents into a RAG chatbot and delivers it to their FastAPI repo as a GitHub Pull Request.
This repo is the backend: web API, GitHub App login and repo access, DataGSM login, document processing, template-based generation pipeline, PR creation, and the OBot embedding / LLM APIs.
The web UI lives in `team-Aing/Obot-client`; the chatbot itself runs in the user's service from the generated `obot_rag/` code.

- Stack: Python 3.12, uv, FastAPI + Pydantic v2, MySQL 8 (SQLAlchemy 2 async + `asyncmy` + Alembic), Jinja2, pytest, ruff (§3).
- Models: Claude Sonnet fills template slots and drafts bot prompts · Qwen3-Embedding-4B served as `obot-embed` (1024 dims) · gemma-4-26b-a4b-it as the OBot LLM.

## Spec

`docs/spec.md` is the source of truth. If code and spec disagree, update the spec first (with the user's OK), then the code.
If the spec is silent or says **TBD**, or the question is listed in §12.0.1, stop and ask. Do not invent behavior.
Do not read the whole spec. List the headings (`grep -n "^##" docs/spec.md`) and read only the section you need.

| Task | Section |
|---|---|
| Product, principles, components, glossary | §1, §2 |
| Stack, MySQL rules | §3 |
| Roles, GitHub App / DataGSM login, sessions, CSRF, ownership | §4 |
| Entities, state machines, slug rules | §5 |
| Features + acceptance criteria | §6 |
| API conventions, endpoint index, request/response | §7 |
| Templates, Claude slot fill, pipeline, retrieval | §8 |
| Generated PR files, index format, runtime API, user `.env` | §9 |
| Security, non-functional | §10, §11 |
| Decisions, open questions, README fixes | §12 |
| Build order | §13 |
| **Task 1 / Task 2 split, handoffs** | §14 |
| Branch (one per feature) / commit / sync / push / PR / merge | §15 |
| CI (implemented), CD (decided design: auto-deploy, one GPU server, self-hosted runner, `GET /health`) | §16 |

## Core rules

- **Scope:** work only inside your task (§14). The branch prefix says which: `feat/t1-*` = Task 1, `feat/t2-*` = Task 2. Touching the other task's modules needs a note in the PR.
- **Done means tested:** a feature is done when its §6 acceptance criteria have tests.
- **Stack is fixed:** do not swap or add stack components (§3) without approval.
- **Claude fills slots with data only.** It never writes code files or changes fixed files. All generated code comes from `templates/obot_rag/fixed/`; Claude's output is validated before rendering (§8).
- **Keys:** no key value (OBot keys, user keys, GitHub tokens) in commits, PRs, logs, or error messages; log key prefixes only. Only key *names* go into `.env.example`. Claude / GPT / Gemini keys and user embedding keys never reach OBot; only the opt-in OBot LLM sends questions to OBot (§1, §10).
- **User repos:** push only to branches starting with `obot/`, never to the base branch. Edits to existing user files stay minimal (2 router lines, dependencies, `.env.example` names, `.gitattributes` `*.npy` lines in `obot` mode, `.gitignore` `.obot_cache/` entry in `user` mode) and idempotent (§1, §4.2, §9).
- **Ownership:** another user's resource returns 404; state-changing requests need the `X-OBot-CSRF` header (§4).
- **Text-to-SQL** in generated code runs with a read-only SQLite authorizer (SELECT only, no PRAGMA/ATTACH, row limit), never keyword matching (§8.5).
- **MySQL:** `utf8mb4`, JSON columns for structured fields, `utf8mb4_bin` for case-sensitive slugs; files and index artifacts never stored in MySQL (§3).
- **Tests** fake GitHub, Anthropic, the embedding model, and the LLM. No network, no model downloads (§11).
- **Commit messages:** English, `<type>(<scope>): <summary>` (§15.2). This overrides any global rule about commit language.

## Workflow (§15)

Follow this order every time. Do not skip or reorder steps.

1. **Branch** from the latest `main`, one branch per feature: `git switch main && git pull origin main && git switch -c <prefix>/<topic>` (prefixes and naming in §15.1).
2. **Implement and test** inside your scope.
3. **Commit** every finished task, one commit per task, after tests and lint pass (`commit` skill).
4. **Pull** the latest `main` into the branch before every push: `git fetch origin && git pull --no-rebase origin main`. Resolve conflicts on the branch, keeping both sides' intent, then re-run tests. Use merge, not rebase, so no force push is ever needed.
5. **Verify and push** when the user asks to push or open a PR: `bash scripts/verify.sh` must pass (`push` skill).
6. **Open a PR and review it.** CI (`ruff`, `pytest`, `guard`; §16.1) runs on the PR. Review with the `code-reviewer` agent and post the review as a PR comment. Fix every high-severity issue and every failing check, commit, pull, push, and review again (`pr` skill).
7. **Merge** once the latest review has no high-severity issue, without waiting to be asked: pull `main` once more, confirm `gh pr checks <n>` all pass and `mergeStateStatus` is `CLEAN` (re-query on `UNKNOWN`), `gh pr merge <n> --merge`, then `git switch main && git pull origin main`.

A request to open a PR covers the re-pushes in steps 6–7.

Never `--force` push, never `--no-verify`, never merge with failing checks, an open high-severity issue, or a conflict.

## Commands

```bash
uv sync                         # install Python 3.12 + dev tools from uv.lock
uv run pytest -q                # in-memory SQLite; no MySQL needed locally
uv run alembic upgrade head     # apply migrations to DATABASE_URL (MySQL 8)
uv run ruff check . && uv run ruff format --check .
bash scripts/verify.sh          # pre-push checks (§15.4)
bash scripts/doctor.sh          # harness / environment check (tools, hooks, agents, uv, gh)
```

## Harness

- Plugin: **Superpowers** is enabled in `.claude/settings.json`. Each developer installs it once: `/plugin install superpowers@claude-plugins-official`. Use its skills for brainstorming, planning, TDD, and debugging. Superpowers is Claude Code only; Codex has no equivalent, so plan and debug there without a skill.
- Project skills: `commit` (§15.2), `push` (§15.3–15.4), `pr` (§15.5–15.6, runs the `code-reviewer` agent and merges), `test`, `write-test`, `review-diff`, `refactor-safely`, `security-checklist`, `api-design`, `docker`, `handle-feedback`, `resolve-reviews`, `find-skill`, `setup-check` (runs `scripts/doctor.sh`).
- Agents: `code-reviewer`, `contradiction-finder`, `doc-polisher`, `prompt-polisher`, `web-researcher`.
- Hooks (`.claude/hooks/`) block irreversible commands (force push, `reset --hard`, …) and secrets in files or printed from `.env`. They need `jq` on `PATH`; without it they silently allow everything. A `SessionStart` hook runs `scripts/doctor.sh --quiet` and reports problems (missing jq, broken hooks) at the start of every session: if it reports any, tell the user before doing other work.
- New machine or "check the setup": use the `setup-check` skill. Shell scripts are pinned to LF in `.gitattributes` so hooks work on Windows clones.
- `.agents/` and `.codex/` hold the same harness for Codex; they are maintained separately from `.claude/`.
