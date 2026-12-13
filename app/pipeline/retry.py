"""One retry loop for the pipeline's HTTP calls (Claude, embedding server, GitHub)."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx

log = logging.getLogger(__name__)

RETRIES = 2  # attempts after the first
TRANSIENT = frozenset({408, 429, 500, 502, 503, 504})


async def _sleep(seconds: float) -> None:  # patched in tests
    await asyncio.sleep(seconds)


async def send(
    request: Callable[[], Awaitable[httpx.Response]],
    *,
    label: str,
    ok: tuple[int, ...] = (200,),
    retry_on: frozenset[int] = TRANSIENT,
    retries: int = RETRIES,
) -> httpx.Response | None:
    """The first response whose status is in `ok`; None once retries are used up or a status
    that will not change on retry comes back. Logs status codes only, never bodies or headers."""
    for attempt in range(retries + 1):
        try:
            r = await request()
        except httpx.HTTPError as e:
            status: int | str = type(e).__name__
        else:
            if r.status_code in ok:
                return r
            status = r.status_code
            if status not in retry_on:
                attempt = retries  # give up now
        log.warning("%s attempt %d failed: %s", label, attempt + 1, status)
        if attempt >= retries:
            return None
        await _sleep(2**attempt)
    return None
