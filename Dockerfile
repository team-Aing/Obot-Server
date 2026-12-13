FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .
RUN uv sync --frozen --no-dev


FROM python:3.12-slim AS runtime

WORKDIR /app
RUN useradd --create-home app
COPY --from=builder --chown=app:app /app /app
# uploads and caches live on a volume mounted here; the dir exists so the volume is app-owned
RUN mkdir -p /app/storage && chown app:app /app/storage

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER app

EXPOSE 8000
# One worker on purpose: job concurrency limits, background tasks and the startup sweep are
# per process (spec F-17). Behind the host's reverse proxy, trust its X-Forwarded-* headers;
# the port is published on 127.0.0.1 only, so nothing else can send them.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
