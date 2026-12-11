---
name: pr
description: Open a pull request against main, review it with the code-reviewer agent, fix issues, and merge once the review passes, following docs/spec.md §15.5–15.6. Use when the user asks to open a PR.
---

# Pull Request → Review → Merge (spec §15.5–15.6)

## 1. Preconditions

- All finished work is committed (§15.2).
- Run the `push` flow (sync with main, verify, push). The branch must track `origin/<branch>` with nothing ahead.
- `gh auth status` must succeed.

## 2. Create the PR

Map the branch to its task (§14: `feat/t1-*` = Task 1, `feat/t2-*` = Task 2) and list the §6 acceptance criteria the PR covers.

```bash
gh pr create --base main --title "<type>(<scope>): <summary>" --body "$(cat <<'BODY'
## Task
Task <1|2> — <topic> (spec §14)

## Changes
- <one line per logical change>

## Acceptance criteria
- [ ] <the §6 ACs this PR covers>
- [ ] ruff and pytest pass

## Out-of-scope changes
- <or "None">
BODY
)"
```

## 3. Review

Delegate to the `code-reviewer` agent: pass the branch name, task number, and PR number. Post its review as a comment (GitHub does not allow approving your own PR):

```bash
gh pr comment <number> --body-file - <<'BODY'
<review from code-reviewer>
BODY
```

## 4. Fix

- High-severity issues: fix, commit (§15.2), run the `push` flow again, and repeat step 3.
- Medium/low issues: fix them or reply on the PR explaining why not.

## 5. Merge (once the latest review has no high-severity issue)

1. `git fetch origin && git pull --no-rebase origin main`. If this brought in new commits, run `bash scripts/verify.sh` and push; if they touch the same files as the PR, repeat step 3.
2. Check: `gh pr checks <number>` shows every check passing (a repo with no checks yet reports none, which is fine), and `gh pr view <number> --json isDraft,mergeStateStatus` shows `isDraft: false` and `mergeStateStatus` `CLEAN` (or `HAS_HOOKS`). `UNKNOWN` means GitHub is still computing: wait a few seconds and query again. `BEHIND`/`DIRTY` → back to step 1; `UNSTABLE`/`BLOCKED` → fix the failing check or report why.
3. `gh pr merge <number> --merge` (keep the branch).
4. `git switch main && git pull origin main`.

Never merge with failing checks, an unresolved high-severity issue, or a conflict.

## 6. Report

Give the user the PR URL, the review verdict, what was fixed, and the merge commit.
