"""OBot embed keys (spec F-10, §12.0): one active key per RAG, stored with reversible
authenticated encryption (Fernet, master key OBOT_KEY_ENCRYPTION_KEY) plus a SHA-256 for lookup.
Never log or return a key value except where the API hands it to its owner."""

import hashlib
import os
import secrets
from functools import lru_cache

from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.models import ApiKey, Rag, new_id, utcnow

KEY_PREFIX = "obk_live_"
ENV_NAME = "OBOT_EMBED_KEY"
SHOWN_PREFIX_LEN = len(KEY_PREFIX) + 4  # e.g. obk_live_ab12 — safe to log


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


async def issue_key(db: AsyncSession, rag_id: str) -> tuple[ApiKey, str]:
    """Create a new key for `rag_id`; returns the row and the raw key (show it once)."""
    raw = KEY_PREFIX + secrets.token_urlsafe(32)
    key = ApiKey(
        key_id=new_id("key_"),
        rag_id=rag_id,
        env_name=ENV_NAME,
        prefix=raw[:SHOWN_PREFIX_LEN],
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
    active key per RAG (uq_api_keys_active_rag_id): a missed lock fails loudly, not silently."""
    try:
        await db.refresh(rag, with_for_update=True)
    except InvalidRequestError:  # the RAG was deleted since the caller loaded it
        raise ApiError(404, "NOT_FOUND", "RAG를 찾을 수 없어요") from None


async def active_key(db: AsyncSession, rag_id: str) -> ApiKey | None:
    q = select(ApiKey).where(ApiKey.rag_id == rag_id, ApiKey.revoked_at.is_(None))
    return (await db.execute(q)).scalars().one_or_none()  # >1 active is a bug: fail loudly


async def revoke_keys(db: AsyncSession, rag_id: str) -> list[str]:
    """Revoke every active key of `rag_id`; returns the revoked prefixes."""
    q = select(ApiKey).where(ApiKey.rag_id == rag_id, ApiKey.revoked_at.is_(None))
    keys = (await db.execute(q)).scalars().all()
    now = utcnow()
    for key in keys:
        key.revoked_at, key.active_rag_id = now, None
    await db.flush()
    return [k.prefix for k in keys]


async def verify_embed_key(db: AsyncSession, raw: str) -> ApiKey | None:
    """Active key matching `raw`, or None (§14 handoff to Task 2; used by F-15)."""
    if not raw.startswith(KEY_PREFIX):
        return None
    # Lookup by SHA-256 of a 256-bit random token: timing leaks nothing an attacker can use (§10)
    q = select(ApiKey).where(ApiKey.key_hash == _hash(raw), ApiKey.revoked_at.is_(None))
    return (await db.execute(q)).scalars().first()
