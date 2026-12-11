#!/usr/bin/env bash
# Pre-push verification (docs/spec.md section 15.4, steps 1-6).
# Prints PASS/FAIL per step; full output only on failure.
set -u

cd "$(dirname "$0")/.." || exit 1

failed=0

if ! git fetch origin --quiet; then
    echo "FAIL  git fetch origin (steps 5-6 need an up-to-date origin/main)"
    exit 1
fi

run_step() {
    local label="$1"
    shift
    local out
    if out="$("$@" 2>&1)"; then
        echo "PASS  $label"
    else
        echo "FAIL  $label"
        echo "$out" | sed 's/^/      /'
        failed=1
    fi
}

check_branch() {
    local branch
    branch="$(git branch --show-current)"
    if [ "$branch" = "main" ]; then
        echo "on main; push from a feature branch"
        return 1
    fi
}

check_clean() {
    local status
    status="$(git status --porcelain)"
    if [ -n "$status" ]; then
        echo "$status"
        return 1
    fi
}

check_lint() {
    uv run ruff check . --quiet && uv run ruff format --check . --quiet
}

check_tests() {
    # exit 5 = no tests collected yet (empty project); anything else non-zero fails
    # PYTHONUTF8=1: needed on Windows where locale is not UTF-8 (CI runs Linux, no issue there)
    PYTHONUTF8=1 uv run pytest -q
    local rc=$?
    [ "$rc" -eq 0 ] || [ "$rc" -eq 5 ]
}

check_forbidden_files() {
    local bad
    bad="$(git diff --name-only origin/main...HEAD \
        | grep -E '(^|/)\.env($|\.)|^storage/|^\.obot_cache/' \
        | grep -vE '(^|/)\.env\.example$')"
    if [ -n "$bad" ]; then
        echo "forbidden files in diff:"
        echo "$bad"
        return 1
    fi
}

check_synced() {
    if ! git merge-base --is-ancestor origin/main HEAD; then
        echo "branch is behind origin/main; run: git pull --no-rebase origin main"
        return 1
    fi
}

run_step "1. branch is not main" check_branch
run_step "2. no uncommitted changes" check_clean
run_step "3. ruff lint + format" check_lint
run_step "4. pytest" check_tests
run_step "5. no .env / storage / .obot_cache files" check_forbidden_files
run_step "6. branch contains latest origin/main" check_synced

if [ "$failed" -ne 0 ]; then
    echo "verify: FAILED"
    exit 1
fi
echo "verify: OK"
