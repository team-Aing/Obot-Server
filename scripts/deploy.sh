#!/usr/bin/env bash
# Deploy OBot (API + web + MySQL + proxy) on the GPU server, spec F-17 / §16.
# Run from ~/obot/Obot-Server; ~/obot/Obot-client sits next to it (OBOT_CLIENT_DIR to change).
# The model servers (obot-embed :8081, gemma :8080) run natively and are not touched here.
set -euo pipefail
cd "$(dirname "$0")/.."
CLIENT_DIR="${OBOT_CLIENT_DIR:-../Obot-client}"

[ -f .env ] || { echo "deploy: .env is missing (copy .env.example and fill it in)"; exit 1; }
[ -d "$CLIENT_DIR" ] || { echo "deploy: $CLIENT_DIR is missing (git clone Obot-client there)"; exit 1; }

for repo in . "$CLIENT_DIR"; do
    git -C "$repo" pull --ff-only origin main
done

docker compose build
docker compose up -d --remove-orphans  # migrate runs first; api waits for it

port="$(grep -E '^OBOT_HTTP_PORT=' .env | cut -d= -f2 || true)"
for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:${port:-80}/api/v1/health" >/dev/null; then
        echo "deploy: OK ($(git rev-parse --short HEAD) / $(git -C "$CLIENT_DIR" rev-parse --short HEAD))"
        exit 0
    fi
    sleep 5
done
echo "deploy: /api/v1/health did not answer in 150 s"
docker compose ps
docker compose logs --tail 50 migrate api proxy
exit 1
