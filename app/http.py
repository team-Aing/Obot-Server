"""The process-wide outbound HTTP client (Claude, embedding server, GitHub writes)."""

from functools import lru_cache

import httpx


@lru_cache
def shared_http() -> httpx.AsyncClient:
    # shortcut: one pooled client for the process lifetime (single uvicorn process, §3)
    return httpx.AsyncClient(limits=httpx.Limits(max_connections=20))
