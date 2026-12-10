---
name: push
description: Sync with main, verify, and push the current branch, following docs/spec.md §15.3–15.4. Use ONLY when the user asks to push or to open a PR (that request also covers re-pushes during review fixes and before merge) — never push on your own initiative.
---

# Push (spec §15.3–15.4)

Push only if every step passes. On any failure: stop, report which step failed and why, fix it, and re-run. Never bypass verification (no `--force`, no `--no-verify`).

## 1. Sync with main (§15.3)

```bash
git fetch origin
git pull --no-rebase origin main
```

On conflict: resolve each file keeping both sides' intent, run tests and lint, then `git commit` the merge. If the conflict is in the other task's modules (§14) and the right resolution is unclear, stop and ask.

## 2. Automated checks

Run `bash scripts/verify.sh` (steps 1–6). If it is missing, run the steps directly:

1. `git branch --show-current` — must not be `main`.
2. `git status --porcelain` — must be empty.
3. `uv run ruff check . --quiet` and `uv run ruff format --check . --quiet` — no errors.
4. `uv run pytest -q` — all tests pass.
5. `git diff --name-only origin/main...HEAD` — no `.env*` (except `.env.example`), `storage/`, or `.obot_cache/` files.
6. `git merge-base --is-ancestor origin/main HEAD` — the branch contains the latest `main`.

## 3. Manual checks

- `git log origin/main..HEAD --oneline` — commits follow §15.2 and stay inside the branch's task scope (§14).
- `git diff --stat origin/main...HEAD` first; open full diffs only for files that need it. Confirm no secrets, key values, or debug code.

## 4. Push

```bash
git push -u origin <current-branch>
```
