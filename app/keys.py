"""OBot keys (spec F-10, §12.0): one active key per RAG and kind (`embed`, `llm`), stored with
reversible authenticated encryption (Fernet, master key OBOT_KEY_ENCRYPTION_KEY) plus a SHA-256
for lookup. Never log or return a key value except where the API hands it to its owner."""

import hashlib
import os
import secrets
from functools import lru_cache
from typing import Literal

from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from app import moderation
from app.errors import ApiError
from app.models import ApiKey, Rag, new_id, utcnow

Kind = Literal["embed", "llm"]
PREFIXES: dict[str, str] = {"embed": "obk_live_", "llm": "obk_llm_"}
ENV_NAMES: dict[str, str] = {"embed": "OBOT_EMBED_KEY", "llm": "OBOT_LLM_KEY"}
KEY_PREFIX, ENV_NAME = PREFIXES["embed"], ENV_NAMES["embed"]
SHOWN_EXTRA = 4  # characters after the kind prefix kept as the loggable prefix


def shown_prefix(raw: str, kind: Kind) -> str:
    """The safe-to-log start of a key, e.g. obk_live_ab12."""
    return raw[: len(PREFIXES[kind]) + SHOWN_EXTRA]


SHOWN_PREFIX_LEN = len(KEY_PREFIX) + SHOWN_EXTRA  # embed keys


@lru_cache
def _fernet() -> Fernet:
    master = os.environ.get("OBOT_KEY_ENCRYPTION_KEY", "")
    if not master:
        raise RuntimeError("OBOT_KEY_ENCRYPTION_KEY is not set")
    return Fernet(master)


def check_master_key() -> None:
    _fernet()


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def encrypt_value(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt_value(ciphertext: str) -> str:
    return _fernet().decrypt(ciphertext.encode()).decode()


def decrypt(key: ApiKey) -> str:
    return _fernet().decrypt(key.key_encrypted.encode()).decode()


async def issue_key(db: AsyncSession, rag_id: str, kind: Kind = "embed") -> tuple[ApiKey, str]:
    """Create a new key for `rag_id`; returns the row and the raw key (show it once)."""
    raw = PREFIXES[kind] + secrets.token_urlsafe(32)
    key = ApiKey(
        key_id=new_id("key_"),
        rag_id=rag_id,
        kind=kind,
        env_name=ENV_NAMES[kind],
        prefix=shown_prefix(raw, kind),
        key_hash=_hash(raw),
        key_encrypted=_fernet().encrypt(raw.encode()).decode(),
        active_rag_id=rag_id,
    )
    db.add(key)
    await db.flush()
    return key, raw


async def lock_rag(db: AsyncSession, rag: Rag) -> None:
    """Take the RAG row lock. Every key change on an existing RAG runs under it, so the plain key
    reads below (READ COMMITTED, app.db) see the latest committed state. The DB also enforces one
    active key per RAG and kind (uq_api_keys_active_rag_kind): a missed lock fails loudly."""
    try:
        await db.refresh(rag, with_for_update=True)
    except InvalidRequestError:  # the RAG was deleted since the caller loaded it
        raise ApiError(404, "NOT_FOUND", "RAG를 찾을 수 없어요") from None


def _of(rag_id: str, kind: Kind):
    return ApiKey.rag_id == rag_id, ApiKey.kind == kind, ApiKey.revoked_at.is_(None)


async def active_key(db: AsyncSession, rag_id: str, kind: Kind = "embed") -> ApiKey | None:
    q = select(ApiKey).where(*_of(rag_id, kind))
    return (await db.execute(q)).scalars().one_or_none()  # >1 active is a bug: fail loudly


async def revoke_keys(db: AsyncSession, rag_id: str, kind: Kind = "embed") -> list[str]:
    """Revoke every active `kind` key of `rag_id`; returns the revoked prefixes."""
    q = select(ApiKey).where(*_of(rag_id, kind))
    keys = (await db.execute(q)).scalars().all()
    now = utcnow()
    for key in keys:
        key.revoked_at, key.active_rag_id = now, None
    await db.flush()
    return [k.prefix for k in keys]


async def verify_key(db: AsyncSession, raw: str, kind: Kind) -> ApiKey | None:
    """Active `kind` key matching `raw`, or None: a key never works on the other kind's API."""
    if not raw.startswith(PREFIXES[kind]):
        return None
    # Lookup by SHA-256 of a 256-bit random token: timing leaks nothing an attacker can use (§10)
    q = select(ApiKey).where(
        ApiKey.key_hash == _hash(raw), ApiKey.kind == kind, ApiKey.revoked_at.is_(None)
    )
    key = (await db.execute(q)).scalars().first()
    if key is not None and await moderation.key_owner_is_suspended(db, key):
        return None
    return key


async def verify_embed_key(db: AsyncSession, raw: str) -> ApiKey | None:
    """Active embed key matching `raw`, or None (§14 handoff to Task 2; used by F-15)."""
    return await verify_key(db, raw, "embed")
