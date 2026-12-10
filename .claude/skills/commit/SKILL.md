---
name: commit
description: Commit a completed task as a single commit, following docs/spec.md §15.2. Use as soon as a task is finished and verified, or when the user asks to commit.
---

# Commit (spec §15.2)

Every finished task gets committed — one commit per completed task (one user request / one feature). Do not split by file or function, and do not leave finished work uncommitted.

1. Run `git status` and `git diff` to see all changes. If on `main`, create a branch first (§15.1).
2. Confirm the task is done and verified: `uv run pytest -q` and `uv run ruff check . && uv run ruff format --check .` pass.
3. Stage the task's files explicitly: `git add <file> ...`. Never `git add .` / `git add -A` if unrelated changes are in the working tree.
4. Run `git diff --staged` and confirm only the task's changes are staged, and that they stay inside the branch's task scope (§14: `feat/t1-*` = Task 1, `feat/t2-*` = Task 2).
5. Commit with `<type>(<scope>): <summary>`
   - type: `feat`, `fix`, `test`, `refactor`, `docs`, `chore`
   - scope: `db`, `auth`, `github`, `rags`, `documents`, `bots`, `keys`, `embed`, `llm`, `pipeline`, `templates`, `admin`, `deploy`, `spec`, `harness`
   - summary: English, imperative, lowercase, no period
6. Never stage `.env*` (except `.env.example`), `storage/`, or `.obot_cache/`. Warn the user if they show up.
7. Do not push here. Finish with `git log --oneline -1`.

Example:
```
feat(documents): add async json/jsonl/csv parsing with progress
```
