"""OBot LLM API (spec F-15a, §7 #44): OpenAI-compatible chat, authorized by a RAG's `obk_llm_` key.
Generated chatbots call it when OBOT_LLM_KEY is set. OBot forwards to the internal gemma server
with its own key and thinking mode off, and returns only the answer and usage."""

import asyncio
import logging
import re
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.errors import ApiError
from app.http import shared_http
from app.models import ApiKey
from app.routers import metered

log = logging.getLogger(__name__)

router = APIRouter(prefix="/llm/v1", tags=["llm"])

LLM_MODEL = "gemma-4-26b-a4b-it"  # the id generated code sends (templates llm/obot.py)
MAX_MESSAGES = 50
MAX_TOTAL_CHARS = 20_000  # ~11k tokens of Korean (1.76 chars/token measured); context is 16k
MAX_OUTPUT = 1024
BUSY_WAIT = 10.0  # seconds queued for the model before a 503
HTTP_TIMEOUT = 60.0
MAX_BODY = 262_144  # 20k chars fully \u-escaped, plus JSON framing
# gemma's llama-server: 4 slots share one `-c 16384` KV cache (unified; /slots showed n_ctx 16384 on
# each of the 4, 2026-12-15). Calls that together overflow it all fail with "Context size has been
# exceeded", so admission counts tokens, not just calls. Without a unified cache each slot gets
# -c/4, so start it with `-c 16384 -np 4 --kv-unified` or change these numbers.
CONTEXT_TOKENS = 16_384
SLOTS = 4
CHARS_PER_TOKEN = 1.5  # for letters: below the 1.76 measured for Korean, so it errs high
# digits are one token each, and symbols, Hanja and emoji one or more: count those at 1 each
_WORDISH = re.compile(r"[\uac00-\ud7a3A-Za-z\s]")
TOKENS_PER_MESSAGE = 8  # chat-template markers around each message


def _text_tokens(text: str) -> int:
    letters = len(_WORDISH.findall(text))
    return int(letters / CHARS_PER_TOKEN) + len(text) - letters


def _cost(body: dict) -> int:
    msgs = body["messages"]
    prompt = sum(_text_tokens(m["content"]) for m in msgs) + TOKENS_PER_MESSAGE * len(msgs)
    return min(prompt + body["max_tokens"], CONTEXT_TOKENS)  # an oversized call runs alone


class TokenGate:
    """First-come first-served admission while calls in flight fit the slots and the context.
    shortcut: per-process, like app.pipeline.limits (one worker, F-17)."""

    def __init__(self, budget: int, slots: int):
        self.budget, self.slots = budget, slots
        self.used = self.running = 0
        self._line: deque[object] = deque()
        self._cond = asyncio.Condition()

    def _admits(self, me: object, cost: int) -> bool:
        first = self._line[0] is me  # no overtaking, so a long call is never starved by short ones
        return first and self.running < self.slots and self.used + cost <= self.budget

    @asynccontextmanager
    async def hold(self, cost: int):
        me = object()
        async with self._cond:
            self._line.append(me)
            try:
                await asyncio.wait_for(
                    self._cond.wait_for(lambda: self._admits(me, cost)), BUSY_WAIT
                )
            except TimeoutError:
                raise ApiError(
                    503, "LLM_UNAVAILABLE", "OBot LLM이 바빠요. 잠시 뒤 다시 시도해 주세요"
                ) from None
            finally:
                self._line.remove(me)
                self._cond.notify_all()  # the next in line may fit now
            self.used += cost
            self.running += 1
        try:
            yield
        finally:
            # give back before any await: a cancel while waiting for the lock must not leak capacity
            self.used -= cost
            self.running -= 1
            async with self._cond:
                self._cond.notify_all()


GATE = TokenGate(CONTEXT_TOKENS, SLOTS)

_llm_key = metered.key_auth("llm", "OBot LLM 키가 올바르지 않아요")


class ChatMsg(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ResponseFormat(BaseModel):
    type: Literal["text", "json_object"]


class ChatReq(BaseModel):
    model: str  # other OpenAI fields (stream, tools, user, ...) are ignored
    messages: list[ChatMsg] = Field(min_length=1, max_length=MAX_MESSAGES)
    max_tokens: int = Field(default=MAX_OUTPUT, ge=1)  # capped at MAX_OUTPUT, not rejected
    temperature: float | None = Field(default=None, ge=0, le=2)
    response_format: ResponseFormat | None = None

    @field_validator("model")
    @classmethod
    def _known_model(cls, v: str) -> str:
        if v != LLM_MODEL:
            raise ValueError(f"model은 {LLM_MODEL}만 쓸 수 있어요")
        return v

    @model_validator(mode="after")
    def _bounded(self):
        if sum(len(m.content) for m in self.messages) > MAX_TOTAL_CHARS:
            raise ValueError(f"messages는 합쳐서 {MAX_TOTAL_CHARS}자 이하여야 해요")
        return self


class ChatAnswer(BaseModel):
    role: str = "assistant"
    content: str


class ChatChoice(BaseModel):
    index: int = 0
    message: ChatAnswer
    finish_reason: str | None


class ChatUsage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ChatRes(BaseModel):
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[ChatChoice]
    usage: ChatUsage


def _upstream_body(req: ChatReq) -> dict:
    body = {
        "model": LLM_MODEL,
        "messages": [m.model_dump() for m in req.messages],
        "max_tokens": min(req.max_tokens, MAX_OUTPUT),
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},  # else it thinks and answers nothing
    }
    if req.temperature is not None:
        body["temperature"] = req.temperature
    if req.response_format is not None:
        body["response_format"] = req.response_format.model_dump()
    return body


async def _post(client: httpx.AsyncClient, body: dict) -> httpx.Response:
    cfg = get_settings()
    async with GATE.hold(_cost(body)):
        try:
            return await client.post(
                f"{cfg.obot_llm_server_url}/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {cfg.obot_llm_server_key}"},
                timeout=HTTP_TIMEOUT,
            )
        except httpx.HTTPError as e:
            log.warning("llm server unreachable: %s", type(e).__name__)
            raise ApiError(502, "LLM_ERROR", "OBot LLM 호출에 실패했어요") from None


def _answer(r: httpx.Response) -> tuple[ChatChoice, ChatUsage]:
    if r.status_code != 200:
        log.warning("llm server returned %s", r.status_code)
        raise ApiError(502, "LLM_ERROR", "OBot LLM 호출에 실패했어요")
    try:
        data = r.json()
        choice = data["choices"][0]
        # shortcut: a reply without `usage` is metered as 0 tokens; llama-server and vLLM always
        # send it, check again if the model server changes
        u = data.get("usage") or {}
        usage = ChatUsage(
            prompt_tokens=int(u.get("prompt_tokens", 0)),
            completion_tokens=int(u.get("completion_tokens", 0)),
            total_tokens=int(u.get("total_tokens", 0)),
        )
        answer = ChatChoice(
            message=ChatAnswer(content=choice["message"]["content"] or ""),
            finish_reason=choice.get("finish_reason"),
        )
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, ValidationError):
        raise ApiError(502, "LLM_ERROR", "OBot LLM 응답을 읽지 못했어요") from None
    return answer, usage


@router.post("/chat/completions", response_model=ChatRes, openapi_extra=metered.json_body(ChatReq))
async def create_chat_completion(
    request: Request,
    key: ApiKey = Depends(_llm_key),
    db: AsyncSession = Depends(get_session),
    client: httpx.AsyncClient = Depends(shared_http),
) -> ChatRes:
    req = await metered.read_json(request, ChatReq, MAX_BODY)
    cfg = get_settings()
    if not cfg.obot_llm_server_url:
        raise ApiError(503, "LLM_UNAVAILABLE", "OBot LLM 서버가 설정되지 않았어요")
    metered.check_rpm(key, cfg.obot_llm_rpm)
    # shortcut: soft daily limit (no per-RAG lock as in embed): an answer takes seconds, and one
    # RAG serves many users at once; in-flight requests may overshoot by their own tokens
    await metered.check_tokens(db, key, cfg.obot_llm_tokens_per_day)
    await db.commit()  # give the connection back while the model writes
    choice, usage = _answer(await _post(client, _upstream_body(req)))
    await metered.record_usage(db, key, usage.total_tokens)
    return ChatRes(created=int(time.time()), model=LLM_MODEL, choices=[choice], usage=usage)
