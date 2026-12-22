FROM python:3.12-slim AS builder
# same uv minor as uv.lock (revision 5); never let uv fetch its own Python into the builder
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY . .
RUN uv sync --frozen --no-dev


FROM python:3.12-slim AS runtime

WORKDIR /app
RUN useradd --create-home app
COPY --from=builder /app /app
# uploads and caches live on a volume mounted here; the dir exists so the volume is app-owned
RUN mkdir -p /app/storage && chown app:app /app/storage

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER app

EXPOSE 8000
# One worker on purpose: job concurrency limits, background tasks and the startup sweep are
# per process (spec F-17). Safe defaults for a bare `docker run`: loopback only, trusting forwarded
# headers from a local proxy only. docker-compose.yml overrides this to set the port
# (OBOT_API_PORT); keep the two in step.
CMD ["uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000", "--workers", "1", \
     "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1"]
