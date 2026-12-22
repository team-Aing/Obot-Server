"""OBot guide chat (spec F-19, §7 #46): the web client's help window. Questions go to the OBot guide
chatbot (team-Aing/Obot-chatbot), which listens on the server's loopback only. The endpoint is
public because the landing page uses it, so every request is bounded here."""

import asyncio
import logging
import time
from collections import Counter
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import optional_user
from app.config import get_settings
from app.db import get_session
from app.errors import ApiError, ErrorRes
from app.http import shared_http
from app.models import User
from app.routers import metered

log = logging.getLogger(__name__)

router = APIRouter(prefix="/guide", tags=["guide"])

MAX_BODY = 65_536  # the longest valid Korean request is about 20 KB
MAX_ANSWER = 4000
TIMEOUT_S = 60.0
# answers at a time: the guide must leave model capacity to the users' own chatbots, and one caller
# must not hold every slot (2, not 1: a school shares one address).
# shortcut: the chatbot may keep working after TIMEOUT_S; cap it there if the model gets crowded
MAX_ACTIVE, MAX_ACTIVE_PER_CALLER = 3, 2
ACTIVE: list[str] = []  # the caller of each answer in progress


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=1000)  # the chatbot's own limit


class GuideReq(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    history: list[Turn] = Field(default_factory=list, max_length=6)


class GuideRes(BaseModel):
    answer: str = Field(min_length=1)


class Window:
    """Accepted requests in the current time window, per caller and in total. Emptied when the
    window ends, and `total` caps its size, so callers cannot make it grow.
    shortcut: per process (one worker, F-17); move to Redis or MySQL if it ever runs several."""

    def __init__(self, seconds: int, per_caller: int, total: int) -> None:
        self.seconds, self.per_caller, self.total = seconds, per_caller, total
        self.counts: Counter[str] = Counter()
        self.started = time.monotonic()

    def is_full(self, caller: str) -> bool:
        now = time.monotonic()
        if now - self.started >= self.seconds:
            self.counts.clear()
            self.started = now
        return self.counts[caller] >= self.per_caller or self.counts.total() >= self.total


WINDOWS = (Window(60, per_caller=10, total=30), Window(86_400, per_caller=200, total=2000))


def _admit(caller: str) -> None:
    if any(w.is_full(caller) for w in WINDOWS):
        raise ApiError(429, "RATE_LIMITED", "질문이 너무 많아요. 잠시 뒤 다시 물어봐 주세요")
    for w in WINDOWS:
        w.counts[caller] += 1


def _is_busy(caller: str) -> bool:
    return len(ACTIVE) >= MAX_ACTIVE or ACTIVE.count(caller) >= MAX_ACTIVE_PER_CALLER


def _require_json(request: Request) -> None:
    """Another website cannot send this type without a CORS preflight, which this API never grants:
    its visitors must not use up the limits."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise ApiError(400, "VALIDATION_ERROR", "Content-Type은 application/json이어야 해요")


def _caller(request: Request, user: User | None) -> str:
    """The user, else the client address (the proxy sets it; a client cannot choose it)."""
    if user:
        return user.user_id
    return request.client.host if request.client else "unknown"


def _unavailable() -> ApiError:
    return ApiError(
        503, "GUIDE_UNAVAILABLE", "도우미가 지금 답할 수 없어요. 잠시 뒤 다시 물어봐 주세요"
    )


async def _ask(client: httpx.AsyncClient, url: str, req: GuideReq) -> str:
    try:
        async with asyncio.timeout(TIMEOUT_S):
            r = await client.post(url, json=req.model_dump(), timeout=TIMEOUT_S)
        r.raise_for_status()
        return GuideRes.model_validate_json(r.content).answer[:MAX_ANSWER]
    except httpx.HTTPStatusError as e:
        log.warning("guide chatbot answered HTTP %s", e.response.status_code)
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValidationError) as e:
        log.warning("guide chatbot failed: %s", type(e).__name__)  # never the question or answer
    raise _unavailable()


@router.post(
    "/chat",
    response_model=GuideRes,
    summary="Ask the OBot guide (public, rate limited)",
    responses={400: {"model": ErrorRes}, 429: {"model": ErrorRes}, 503: {"model": ErrorRes}},
    openapi_extra=metered.json_body(GuideReq),
)
async def guide_chat(
    request: Request,
    user: User | None = Depends(optional_user),
    db: AsyncSession = Depends(get_session),
    client: httpx.AsyncClient = Depends(shared_http),
) -> GuideRes:
    await db.commit()  # give the connection back: the body and the answer can be slow
    _require_json(request)
    req = await metered.read_json(request, GuideReq, MAX_BODY)
    url, caller = get_settings().obot_guide_url, _caller(request, user)
    if not url or _is_busy(caller):
        raise _unavailable()
    _admit(caller)
    ACTIVE.append(caller)  # no await since _is_busy, so requests cannot slip past it together
    try:
        return GuideRes(answer=await _ask(client, url, req))
    finally:
        ACTIVE.remove(caller)
