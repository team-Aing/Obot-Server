"""Admin moderation: user suspension, failure logging, admin audit trail."""

import logging
from datetime import timedelta

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import AdminAction, ApiKey, FailureLog, Rag, User, new_id, utcnow

log = logging.getLogger(__name__)

_FAILURE_LOG_TTL = timedelta(days=90)


async def suspend_user(db: AsyncSession, user: User, reason: str, admin_id: str) -> None:
    user.suspended_at = utcnow()
    user.suspended_reason = reason
    await _record_admin_action(db, admin_id, "suspend", user.user_id, reason)


async def unsuspend_user(db: AsyncSession, user: User, admin_id: str) -> None:
    user.suspended_at = None
    user.suspended_reason = None
    await _record_admin_action(db, admin_id, "unsuspend", user.user_id, None)


async def key_owner_is_suspended(db: AsyncSession, key: ApiKey) -> bool:
    """True when the key's RAG owner is currently suspended."""
    rag = await db.get(Rag, key.rag_id)
    if rag is None:
        return False
    owner = await db.get(User, rag.user_id)
    return owner is not None and owner.suspended_at is not None


async def log_failure(factory: async_sessionmaker[AsyncSession], key_id: str, message: str) -> None:
    """Record a user-visible failure. Uses a separate session so errors never affect the caller."""
    try:
        async with factory() as s:
            s.add(
                FailureLog(
                    log_id=new_id("flg_"),
                    key_id=key_id,
                    occurred_at=utcnow(),
                    message=message,
                )
            )
            await s.commit()
    except Exception:
        log.exception("failed to record failure log for key %s", key_id[:12])


async def purge_old_failure_logs(db: AsyncSession) -> None:
    cutoff = utcnow() - _FAILURE_LOG_TTL
    await db.execute(delete(FailureLog).where(FailureLog.occurred_at < cutoff))


async def _record_admin_action(
    db: AsyncSession,
    admin_id: str,
    action: str,
    target_user_id: str,
    reason: str | None,
) -> None:
    db.add(
        AdminAction(
            action_id=new_id("act_"),
            admin_id=admin_id,
            action=action,
            target_user_id=target_user_id,
            reason=reason,
            occurred_at=utcnow(),
        )
    )
    await db.flush()
