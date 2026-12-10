#!/usr/bin/env bash
# Environment check for the OBot Server harness (docs/spec.md §15, CLAUDE.md "Harness").
#   bash scripts/doctor.sh          full check, exit 1 if anything required is missing.
#                                   Note: runs `uv sync --locked`, which installs into .venv.
#   bash scripts/doctor.sh --quiet  fast offline check for the SessionStart hook (tools +
#                                   2 Claude hook tests):
#                                   prints only problems, always exits 0
set -u
cd "$(dirname "$0")/.." || exit 1

QUIET=0
[ "${1:-}" = "--quiet" ] && QUIET=1

fails=0
warns=0
ok()   { [ "$QUIET" -eq 1 ] || echo "OK    $1"; }
fail() { echo "FAIL  $1"; [ -n "${2:-}" ] && echo "      fix: $2"; fails=$((fails + 1)); }
warn() { echo "WARN  $1"; [ -n "${2:-}" ] && echo "      fix: $2"; warns=$((warns + 1)); }

case "$(uname -s)" in
    MINGW* | MSYS* | CYGWIN*) OS=windows ;;
    Darwin) OS=mac ;;
    *) OS=linux ;;
esac

install_hint() {
    case "$1:$OS" in
        jq:windows) echo "winget install jqlang.jq, then restart Claude Code / the terminal" ;;
        jq:mac) echo "brew install jq" ;;
        jq:linux) echo "sudo apt-get install -y jq (or your distro's package manager)" ;;
        uv:windows) echo 'powershell -c "irm https://astral.sh/uv/install.ps1 | iex"' ;;
        uv:*) echo "curl -LsSf https://astral.sh/uv/install.sh | sh" ;;
        gh:windows) echo "winget install GitHub.cli, then gh auth login" ;;
        gh:mac) echo "brew install gh, then gh auth login" ;;
        gh:linux) echo "see https://github.com/cli/cli#installation, then gh auth login" ;;
    esac
}

# ── 1. Tools ────────────────────────────────────────────────────────────────
command -v git >/dev/null && ok "git" || fail "git not found" "install git"

if command -v jq >/dev/null; then
    ok "jq $(jq --version)"
else
    hint="$(install_hint jq)"
    if [ "$OS" = windows ] && ls "${LOCALAPPDATA:-/nonexistent}"/Microsoft/WinGet/Packages/jqlang.jq_*/jq.exe >/dev/null 2>&1; then
        hint="jq is installed but not on this process's PATH: restart Claude Code / the terminal"
    fi
    fail "jq not found: hooks are OFF (they let every command and file write through)" "$hint"
fi

command -v uv >/dev/null && ok "uv $(uv --version | cut -d' ' -f2)" || fail "uv not found" "$(install_hint uv)"
command -v gh >/dev/null && ok "gh" || fail "gh (GitHub CLI) not found: needed for PRs and merges" "$(install_hint gh)"

# ── 2. Hooks actually block ─────────────────────────────────────────────────
run_hook() { printf '%s' "$2" | bash "$1" >/dev/null 2>&1; echo $?; }
codex_denies() { printf '%s' "$1" | bash .codex/hooks/dispatcher/pre-tool-use.sh 2>/dev/null | grep -q '"deny"'; }

if command -v jq >/dev/null; then
    hook=.claude/hooks/preToolUse.sh
    force='{"tool_name":"Bash","tool_input":{"command":"git push --force origin main"}}'
    safe='{"tool_name":"Bash","tool_input":{"command":"git status"}}'
    key="obk_live_$(printf 'a%.0s' $(seq 1 24))"
    secret="{\"tool_name\":\"Write\",\"tool_input\":{\"file_path\":\"x.py\",\"content\":\"K='$key'\"}}"
    clean='{"tool_name":"Write","tool_input":{"file_path":"x.py","content":"x = 1"}}'

    # quick mode: the two checks that matter (are the Claude hooks really blocking?)
    [ "$(run_hook $hook "$force")" = 2 ] && ok "Claude hook blocks force push" || fail "Claude hook does not block force push" "check .claude/hooks/"
    [ "$(run_hook $hook "$secret")" = 2 ] && ok "Claude hook blocks secret writes" || fail "Claude hook does not block secret writes" "check .claude/hooks/"

    if [ "$QUIET" -eq 0 ]; then
        jq -e . .claude/settings.json >/dev/null 2>&1 && ok ".claude/settings.json is valid JSON" || fail ".claude/settings.json is not valid JSON"
        jq -e . .codex/hooks.json >/dev/null 2>&1 && ok ".codex/hooks.json is valid JSON" || fail ".codex/hooks.json is not valid JSON"
        [ "$(run_hook $hook "$safe")" = 0 ] && ok "Claude hook allows safe commands" || fail "Claude hook blocks a safe command" "check .claude/hooks/"
        [ "$(run_hook $hook "$clean")" = 0 ] && ok "Claude hook allows clean writes" || fail "Claude hook blocks a clean write" "check .claude/hooks/"
        codex_denies "$force" && ok "Codex hook blocks force push" || fail "Codex hook does not block force push" "check .codex/hooks/"
        codex_denies "$secret" && ok "Codex hook blocks secret writes" || fail "Codex hook does not block secret writes" "check .codex/hooks/"
        codex_denies "$safe" && fail "Codex hook blocks a safe command" "check .codex/hooks/" || ok "Codex hook allows safe commands"
        codex_denies "$clean" && fail "Codex hook blocks a clean write" "check .codex/hooks/" || ok "Codex hook allows clean writes"
    fi
fi

# ── 3. Agents, skills, plugin (full mode) ───────────────────────────────────
count() { local n=0 f; for f in "$@"; do [ -e "$f" ] && n=$((n + 1)); done; echo "$n"; }

if [ "$QUIET" -eq 0 ]; then
    for f in .claude/agents/*.md .claude/skills/*/SKILL.md .agents/skills/*/SKILL.md; do
        [ -e "$f" ] || continue
        [ "$(head -n 1 "$f")" = "---" ] || { fail "$f has no frontmatter"; continue; }
        front="$(awk 'NR==1{next} /^---$/{exit} {print}' "$f")"
        printf '%s\n' "$front" | grep -q '^name:' || fail "$f frontmatter has no name:"
        printf '%s\n' "$front" | grep -q '^description:' || fail "$f frontmatter has no description:"
    done
    ok "agents: $(count .claude/agents/*.md) Claude, $(count .codex/agents/*.toml) Codex · skills: $(count .claude/skills/*/SKILL.md) Claude, $(count .agents/skills/*/SKILL.md) Codex"

    plugins="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins/installed_plugins.json"
    if [ -f "$plugins" ] && grep -q '"superpowers@claude-plugins-official"' "$plugins"; then
        ok "Superpowers plugin installed"
    else
        warn "Superpowers plugin not found (Claude Code only)" "/plugin install superpowers@claude-plugins-official"
    fi
fi

# ── 4. Full mode only: project and GitHub (slower, may use the network) ─────
if [ "$QUIET" -eq 0 ]; then
    if command -v uv >/dev/null; then
        uv lock --check >/dev/null 2>&1 && ok "uv.lock is up to date" || fail "uv.lock is out of date" "uv lock"
        uv sync --locked >/dev/null 2>&1 && ok "uv sync (Python 3.12 + dev tools)" || fail "uv sync failed" "run uv sync and read the error"
        uv run ruff --version >/dev/null 2>&1 && ok "ruff runs" || fail "ruff does not run" "uv sync"
        uv run pytest --version >/dev/null 2>&1 && ok "pytest runs" || fail "pytest does not run" "uv sync"
    fi
    if command -v gh >/dev/null; then
        gh auth status >/dev/null 2>&1 && ok "gh is logged in" || fail "gh is not logged in" "gh auth login"
    fi
    branch="$(git branch --show-current)"
    git remote get-url origin >/dev/null 2>&1 && ok "origin: $(git remote get-url origin)" || fail "no origin remote"
    ok "current branch: $branch"
fi

# ── Summary ─────────────────────────────────────────────────────────────────
if [ "$QUIET" -eq 1 ]; then
    if [ "$fails" -gt 0 ] || [ "$warns" -gt 0 ]; then
        echo "OBot harness check found problems (above). Tell the user and fix them before relying on hooks; 'bash scripts/doctor.sh' gives the full report."
    fi
    exit 0
fi
echo "doctor: $fails failed, $warns warnings"
[ "$fails" -eq 0 ]
