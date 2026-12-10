---
name: pr
description: Open a pull request against main and post a code review on it, following docs/spec.md §15.4. Use ONLY when the user explicitly asks to open a PR.
---

# Pull Request + Code Review (spec §15.4)

## 1. Preconditions

- The branch must already be pushed (`git status -sb` shows it tracking `origin/<branch>` with nothing ahead). If not, stop and tell the user to run the `push` flow first.
- `gh auth status` must succeed.

## 2. Create the PR

Map the branch to its task (§14: `feat/t1-*` = Task 1, `feat/t2-*` = Task 2) and list the §6 acceptance criteria the PR covers.

```bash
gh pr create --base main --title "<type>(<scope>): <summary>" --body "$(cat <<'EOF'
## Task
Task <1|2> — <topic> (spec §14)

## Changes
- <one line per logical change>

## Acceptance criteria
- [ ] <the §6 ACs this PR covers>
- [ ] ruff and pytest pass

## Out-of-scope changes
- <or "None">
EOF
)"
```

## 3. Review

Delegate to the `code-reviewer` agent: pass the branch name, task number, and PR number.
It returns a review in its fixed comment format.

## 4. Post the review

```bash
gh pr comment <number> --body-file - <<'EOF'
<review from code-reviewer>
EOF
```
(GitHub does not allow approving your own PR, so use a comment.)

## 5. Report

Give the user the PR URL and the verdict. If there are issues, list them and fix them before any merge.
Do not merge unless the user asks (§15.5: `gh pr merge <number> --merge`; keep the branch).
