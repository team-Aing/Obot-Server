---
name: docker
description: Dockerfile and docker-compose guide for OBot Server — uv-based Python image, layer caching, non-root runtime, and compose wiring for the API, MySQL, Redis, and the OBot model servers. Use when writing or changing Docker files (F-17).
---

# Docker Guide (OBot Server)

Deployment target (spec F-17): one server running the API, MySQL, Redis (job queue), and the OBot model servers (Qwen3-Embedding-4B, gemma-4-26b-a4b-it via vLLM). All secrets come from the server `.env`, never from the image.

## Dockerfile (API)

Build the virtualenv with uv in one stage and ship only the venv and source in a slim runtime.

```dockerfile
FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY . .
RUN uv sync --locked --no-dev

FROM python:3.12-slim
WORKDIR /app
RUN useradd --create-home app
COPY --from=builder --chown=app:app /app /app
ENV PATH="/app/.venv/bin:$PATH"
USER app
EXPOSE 8000
CMD ["uvicorn", "obot_server.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

Rules:
- Copy `pyproject.toml` + `uv.lock` and install dependencies **before** copying the source, so code changes don't reinstall everything.
- Pin base images to a version (`python:3.12-slim`). Use a digest for production releases. Never `latest` for runtime images.
- Run as a non-root user.
- Uploaded files (`storage/`) live on a mounted volume, never inside the image.

## docker-compose.yml

Wire services with real healthchecks so the API never starts against a database that isn't ready.

```yaml
services:
  api:
    build: .
    env_file: .env
    ports: ["8000:8000"]
    volumes: ["./storage:/app/storage"]
    depends_on:
      mysql: { condition: service_healthy }
      redis: { condition: service_started }

  worker:            # background jobs: document parsing, PR creation (arq)
    build: .
    env_file: .env
    command: ["arq", "obot_server.jobs.WorkerSettings"]
    volumes: ["./storage:/app/storage"]
    depends_on:
      mysql: { condition: service_healthy }
      redis: { condition: service_started }

  mysql:
    image: mysql:8.4
    environment:
      MYSQL_DATABASE: obot
      MYSQL_USER: obot
      MYSQL_PASSWORD: ${MYSQL_PASSWORD}
      MYSQL_ROOT_PASSWORD: ${MYSQL_ROOT_PASSWORD}
    command: ["--character-set-server=utf8mb4", "--collation-server=utf8mb4_0900_ai_ci"]
    volumes: ["mysql-data:/var/lib/mysql"]
    healthcheck:
      test: ["CMD", "mysqladmin", "ping", "-h", "localhost"]
      interval: 10s
      retries: 5

  redis:
    image: redis:7

volumes:
  mysql-data:
```

The model servers (vLLM for Gemma, the embedding server for Qwen3) need accelerator settings that depend on the host. Add them as separate services once the host is known, and keep them reachable only on the internal network. The API proxies `/embed/v1` and `/llm/v1` and enforces keys and rate limits.

## .dockerignore

```
.git
.env*
!.env.example
storage/
.obot_cache/
__pycache__/
.venv/
.pytest_cache/
.ruff_cache/
```
