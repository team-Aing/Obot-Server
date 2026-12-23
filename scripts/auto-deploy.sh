#!/usr/bin/env bash
# Auto deploy of Obot-Server on the GPU server (spec §16.2): when main has a new commit whose CI
# passed, rebuild and restart the API. The server polls instead of hosting a GitHub Actions runner
# because the repo is public: no pull request can ever run code here. The web client has its own
# timer in Obot-client.
#
# Install once, as the user that owns ~/obot (`ubuntu`; edit User= and the path otherwise):
#   cd ~/obot/Obot-Server/deploy
#   sudo cp obot-server-deploy.service obot-server-deploy.timer /etc/systemd/system/
#   sudo systemctl daemon-reload && sudo systemctl enable --now obot-server-deploy.timer
# Logs: sudo journalctl -u obot-server-deploy   Off: sudo systemctl disable --now obot-server-deploy.timer
# A commit that failed, or whose deploy was cut off (reboot), is not retried; to retry it: bash scripts/auto-deploy.sh --force
set -euo pipefail

REPO=team-Aing/Obot-Server
MIN_FREE_MB="${MIN_FREE_MB:-700}"  # a build must not get the model servers killed

ci_passed() {
    curl -fsS -m 20 "https://api.github.com/repos/$REPO/actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=$1" \
        | python3 -c '
import json, sys
runs = json.load(sys.stdin)["workflow_runs"]
sys.exit(not (runs and runs[0]["conclusion"] == "success"))'
}

healthy() {
    local port
    port="$(docker compose config --format json \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["proxy"]["environment"]["OBOT_HTTP_PORT"])')" || return 1
    for _ in $(seq 1 30); do
        curl -fsS -m 10 -o /dev/null "http://127.0.0.1:${port}/api/v1/health" && return 0
        sleep 5
    done
    return 1
}

give_up() {  # $1 = commit deployed before, $2 = failed commit: leave the checkout on what runs
    echo "$2" > .git/auto-deploy-failed
    git reset -q --keep "$1"
}

start() {  # $1 = commit deployed before; migrate runs first, web keeps its current image
    docker compose up -d || return 1
    # nginx reads its template only at start, and compose does not notice an edited file
    if ! git diff --quiet "$1" HEAD -- deploy/nginx.conf.template; then
        docker compose up -d --no-deps --force-recreate proxy || return 1
    fi
    healthy
}

main() {  # the whole body is read before `git merge` can rewrite this file
    cd "$(dirname "$0")/.."
    exec 9>../.auto-deploy-web.lock  # shared with Obot-client's auto deploy and deploy.sh
    flock -n 9 || { echo "another deploy is running"; exit 0; }

    [ "$(git rev-parse --abbrev-ref HEAD)" = main ] || { echo "Obot-Server is not on main"; exit 1; }
    git fetch -q origin main
    local before sha free old
    before="$(git rev-parse HEAD)"
    sha="$(git rev-parse origin/main)"
    if [ "${1:-}" != --force ]; then
        [ "$before" != "$sha" ] || exit 0
        [ "$(cat .git/auto-deploy-failed 2>/dev/null)" != "$sha" ] || exit 0
    fi
    git merge-base --is-ancestor HEAD "$sha" || { echo "main has local commits, not deploying"; exit 1; }
    ci_passed "$sha" || { echo "${sha:0:7}: waiting for CI to pass"; exit 0; }
    free="$(awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo)"
    [ "$free" -ge "$MIN_FREE_MB" ] || { echo "${sha:0:7}: only ${free} MB free, waiting"; exit 0; }

    echo "${sha:0:7}: deploying"
    old="$(docker image inspect -f '{{.Id}}' obot-server:rollback-auto 2>/dev/null || true)"
    # the image that runs now; `latest` may be a build that never started
    docker tag "$(docker inspect -f '{{.Image}}' "$(docker compose ps -aq api)")" obot-server:rollback-auto
    git merge -q --ff-only "$sha"
    if ! docker compose build api; then
        echo "${sha:0:7}: build failed, the running version stays"
        give_up "$before" "$sha"
        exit 1
    fi

    if ! start "$before"; then
        echo "${sha:0:7}: unhealthy, going back to ${before:0:7}"
        docker compose ps || true
        docker compose logs --tail 50 migrate api proxy || true
        give_up "$before" "$sha"  # also restores docker-compose.yml and the nginx template
        docker tag obot-server:rollback-auto obot-server:latest
        # --no-deps: the old image does not know the new migration, so its migrate step would fail
        docker compose up -d --no-deps api web || true  # still restore the proxy below
        docker compose up -d --no-deps --force-recreate proxy || true
        if healthy; then echo "${before:0:7}: running again"; else echo "${before:0:7}: still unhealthy"; fi
        exit 1
    fi

    # keep one previous image; an image that still has another name was kept by a person
    if [ -n "$old" ] && [ "$(docker image inspect -f '{{len .RepoTags}}' "$old" 2>/dev/null)" = 0 ]; then
        docker image rm "$old" >/dev/null || true
    fi
    echo "${sha:0:7}: deployed"
}

main "$@"
