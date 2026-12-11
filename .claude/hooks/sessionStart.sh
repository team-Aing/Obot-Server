#!/bin/bash
# Session start: fast offline harness check. Prints only problems (missing jq = hooks off, etc.);
# Claude Code adds the output to the session context so the agent tells the user.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
bash "$ROOT/scripts/doctor.sh" --quiet
exit 0
