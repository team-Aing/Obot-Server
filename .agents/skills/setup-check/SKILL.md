---
name: setup-check
description: Check that this machine can run the OBot Server harness — tools (git, jq, uv, gh), hooks that actually block, agents, skills, Superpowers, uv environment, GitHub login — and fix what can be fixed. Use when the user asks to check or set up the environment ("세팅 확인해줘", "환경 확인해줘", "하네스 되는지 봐줘"), on a new machine, or when the session-start check reported a problem.
---

# Setup check

1. Run `bash scripts/doctor.sh`. It prints `OK` / `WARN` / `FAIL` per item with a `fix:` line, and exits 1 if anything required failed.
2. Fix what is safe to fix without asking:
   - `uv.lock is out of date` / `uv sync failed` → `uv sync` (or `uv lock` if the lock is stale), then read any error.
3. Do not install system tools or log in on the user's behalf. For each remaining `FAIL` / `WARN`, give the user the exact `fix:` command. The common ones:
   - `jq not found` → hooks are OFF: every command and file write goes through unchecked. Install jq (`winget install jqlang.jq` / `brew install jq` / `apt-get install jq`), then restart Claude Code / Codex so the new `PATH` is picked up.
   - `gh is not logged in` → `gh auth login`.
   - `Superpowers plugin not found` → `/plugin install superpowers@claude-plugins-official` (Claude Code only).
4. After the user fixes something, run `bash scripts/doctor.sh` again and confirm `0 failed`.
5. Report as a short table: item, status, what was fixed or what the user must run.
