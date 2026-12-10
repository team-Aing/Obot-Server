"""OBot embed keys (spec F-10, §12.0): one active key per RAG, stored with reversible
authenticated encryption (Fernet, master key OBOT_KEY_ENCRYPTION_KEY) plus a SHA-256 for lookup.
Never log or return a key value except where the API hands it to its owner."""

import hashlib
import os
import secrets
from functools import lru_cache

from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ApiKey, new_id, utcnow

KEY_PREFIX = "obk_live_"
ENV_NAME = "OBOT_EMBED_KEY"
SHOWN_PREFIX_LEN = len(KEY_PREFIX) + 4  # e.g. obk_live_ab12 — safe to log


@lru_cache
def _fernet() -> Fernet:
    master = os.environ.get("OBOT_KEY_ENCRYPTION_KEY", "")
    if not master:
        raise RuntimeError("OBOT_KEY_ENCRYPTION_KEY is not set")
    return Fernet(master)


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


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
    )
    db.add(key)
    await db.flush()
    return key, raw


async def active_key(db: AsyncSession, rag_id: str) -> ApiKey | None:
    q = select(ApiKey).where(ApiKey.rag_id == rag_id, ApiKey.revoked_at.is_(None))
    return (await db.execute(q)).scalars().one_or_none()  # >1 active is a bug: fail loudly


async def revoke_keys(db: AsyncSession, rag_id: str) -> list[str]:
    """Revoke every active key of `rag_id`; returns the revoked prefixes."""
    q = select(ApiKey).where(ApiKey.rag_id == rag_id, ApiKey.revoked_at.is_(None))
    keys = (await db.execute(q)).scalars().all()
    now = utcnow()
    for key in keys:
        key.revoked_at = now
    await db.flush()
    return [k.prefix for k in keys]


async def verify_embed_key(db: AsyncSession, raw: str) -> ApiKey | None:
    """Active key matching `raw`, or None (§14 handoff to Task 2; used by F-15)."""
    if not raw.startswith(KEY_PREFIX):
        return None
    digest = _hash(raw)
    q = select(ApiKey).where(ApiKey.key_hash == digest, ApiKey.revoked_at.is_(None))
    key = (await db.execute(q)).scalars().first()
    # §10: constant-time comparison on verify
    return key if key and secrets.compare_digest(key.key_hash, digest) else None
