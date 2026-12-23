#!/usr/bin/env bash
# Deploy OBot (API + web + MySQL + proxy) on the GPU server, spec F-17 / §16.
# Run from ~/obot/Obot-Server with .env and db.env filled in; ~/obot/Obot-client sits next to it
# (export OBOT_CLIENT_DIR to change). The model servers (obot-embed :8081, gemma :8080) run
# natively and are not touched here.
set -euo pipefail

dump() {
    docker compose ps || true
    docker compose logs --tail 50 migrate api web proxy || true
}

pull_main() {  # never fast-forward some other branch that happens to be checked out
    local branch
    branch="$(git -C "$1" rev-parse --abbrev-ref HEAD)"
    [ "$branch" = main ] || { echo "deploy: $1 is on '$branch', switch it to main first"; exit 1; }
    git -C "$1" pull --ff-only origin main
}

main() {  # the whole body is read before `git pull` can rewrite this file
    cd "$(dirname "$0")/.."
    exec 9>../.auto-deploy-web.lock  # shared with both auto deploys; wait for a running one
    flock -n 9 || { echo "deploy: waiting for a running deploy"; flock 9; }
    export OBOT_CLIENT_DIR="${OBOT_CLIENT_DIR:-../Obot-client}"
    for f in .env db.env; do
        [ -f "$f" ] || { echo "deploy: $f is missing (copy $f.example and fill it in)"; exit 1; }
    done
    [ -d "$OBOT_CLIENT_DIR" ] || { echo "deploy: $OBOT_CLIENT_DIR is missing (clone Obot-client)"; exit 1; }

    pull_main .
    pull_main "$OBOT_CLIENT_DIR"

    trap dump ERR
    docker compose build
    docker compose up -d --remove-orphans  # migrate runs first; api waits for it

    # the port compose actually uses (.env or the shell), not a second guess at it
    local port
    port="$(docker compose config --format json \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["services"]["proxy"]["environment"]["OBOT_HTTP_PORT"])')"
    for _ in $(seq 1 30); do
        if curl -fsS "http://127.0.0.1:${port}/api/v1/health" >/dev/null; then
            echo "deploy: OK ($(git rev-parse --short HEAD) / $(git -C "$OBOT_CLIENT_DIR" rev-parse --short HEAD))"
            return 0
        fi
        sleep 5
    done
    echo "deploy: /api/v1/health did not answer in 150 s"
    dump
    exit 1
}

main "$@"
