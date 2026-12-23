"""Admin moderation (spec F-20): suspension, key revoke, deletes, action log, failure log.

Every admin function commits its change and its `AdminAction` together. `app.documents.service`
and `app.pipeline.job` import this module, so what they define is imported inside functions."""

import logging
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.documents import storage
from app.errors import ApiError
from app.models import AdminAction, ApiKey, Bot, FailureLog, Rag, User, new_id, utcnow

log = logging.getLogger(__name__)

_FAILURE_LOG_TTL = timedelta(days=90)


def _not_found(message: str) -> ApiError:
    return ApiError(404, "NOT_FOUND", message)


def _record(
    db: AsyncSession,
    admin: User,
    action: str,
    target_type: str,
    target_id: str,
    label: str,
    reason: str | None = None,
) -> None:
    db.add(
        AdminAction(
            action_id=new_id("act_"),
            admin_id=admin.user_id,
            admin_login=admin.github_login or admin.name,
            action=action,
            target_type=target_type,
            target_id=target_id,
            target_label=label,
            reason=reason,
        )
    )


async def _locked_user(db: AsyncSession, user_id: str) -> User:
    user = await db.get(User, user_id, with_for_update=True, populate_existing=True)
    if user is None:
        raise _not_found("사용자를 찾을 수 없어요")
    return user


async def suspend_user(db: AsyncSession, admin: User, user_id: str, reason: str) -> None:
    user = await _locked_user(db, user_id)
    if user.role == "admin":
        raise ApiError(409, "CONFLICT", "관리자 계정은 정지할 수 없어요")
    if user.suspended_at is not None:
        raise ApiError(409, "CONFLICT", "이미 정지된 사용자예요")
    user.suspended_at, user.suspended_reason = utcnow(), reason
    _record(db, admin, "suspend", "user", user_id, user.github_login or user.name, reason)
    await db.commit()


async def unsuspend_user(db: AsyncSession, admin: User, user_id: str) -> None:
    user = await _locked_user(db, user_id)
    if user.suspended_at is None:
        raise ApiError(409, "CONFLICT", "정지된 사용자가 아니에요")
    user.suspended_at = user.suspended_reason = None
    _record(db, admin, "unsuspend", "user", user_id, user.github_login or user.name)
    await db.commit()


async def revoke_key(db: AsyncSession, admin: User, key_id: str, reason: str) -> None:
    from app import keys

    key = await db.get(ApiKey, key_id)
    rag = await db.get(Rag, key.rag_id) if key else None
    if rag is None:
        raise _not_found("키를 찾을 수 없어요")
    await keys.lock_rag(db, rag)  # every key change runs under it
    await db.refresh(key)
    if key.revoked_at is not None:
        raise ApiError(409, "CONFLICT", "이미 폐기된 키예요")
    key.revoked_at, key.active_rag_id = utcnow(), None
    _record(db, admin, "revoke_key", "key", key_id, key.prefix, reason)
    await db.commit()


async def admin_delete_bot(
    db: AsyncSession, admin: User, bot_id: str, with_data: bool = False
) -> None:
    from app.documents.service import lock_for_write

    bot = await db.get(Bot, bot_id)
    rag = await db.get(Rag, bot.rag_id) if bot else None
    if rag is None:
        raise _not_found("봇을 찾을 수 없어요")
    await lock_for_write(db, rag)  # 409 while a PR job is building from the RAG
    # read again: its owner may have deleted it while we waited for the lock
    bot = await db.get(Bot, bot_id, populate_existing=True)
    if bot is None:
        raise _not_found("봇을 찾을 수 없어요")
    others = select(Bot.bot_id).where(Bot.rag_id == rag.rag_id, Bot.bot_id != bot_id).limit(1)
    last = await db.scalar(others) is None
    if last and not with_data:  # a stale page told the admin that the data stays
        msg = "이 데이터를 쓰는 마지막 봇이라 데이터도 함께 지워져요. 새로고침한 뒤 확인해 주세요"
        raise ApiError(409, "CONFLICT", msg)
    _record(db, admin, "delete_bot", "bot", bot_id, bot.name)
    if last:
        _record(db, admin, "delete_rag", "rag", rag.rag_id, rag.name or rag.rag_id)
    await db.delete(rag if last else bot)  # F-13: the last bot takes its RAG along (cascade)
    await db.commit()
    if last:
        storage.remove_rag(rag.rag_id)


async def admin_delete_rag(db: AsyncSession, admin: User, rag_id: str) -> None:
    from app.documents.service import lock_for_write

    rag = await db.get(Rag, rag_id)
    if rag is None:
        raise _not_found("RAG를 찾을 수 없어요")
    await lock_for_write(db, rag)
    _record(db, admin, "delete_rag", "rag", rag_id, rag.name or rag_id)
    await db.delete(rag)
    await db.commit()
    storage.remove_rag(rag_id)


async def key_owner_is_suspended(db: AsyncSession, key: ApiKey) -> bool:
    q = select(User.suspended_at).join(Rag, Rag.user_id == User.user_id)
    return await db.scalar(q.where(Rag.rag_id == key.rag_id)) is not None


async def log_failure(
    factory: async_sessionmaker[AsyncSession],
    user_id: str,
    kind: str,
    target: str,
    code: str,
    message: str,
    rag_id: str | None = None,
) -> None:
    """Never raises. Call it only when no other open session holds the user's or RAG's row lock."""
    try:
        async with factory() as db:
            # RAG, then user: the order uploads lock them in. The foreign key checks of the insert
            # would otherwise take them in index order and could deadlock with an upload.
            share = {"read": True}
            if rag_id and await db.get(Rag, rag_id, with_for_update=share) is None:
                rag_id = None  # deleted since: keep the log without it
            if await db.get(User, user_id, with_for_update=share) is None:
                return
            db.add(
                FailureLog(
                    failure_id=new_id("fail_"),
                    user_id=user_id,
                    rag_id=rag_id,
                    kind=kind,
                    target=target,
                    code=code,
                    message=message,
                )
            )
            await db.commit()
    except Exception:
        log.exception("could not write the failure log (%s, %s)", kind, code)


async def purge_old_failure_logs(db: AsyncSession) -> None:
    cutoff = utcnow() - _FAILURE_LOG_TTL
    await db.execute(delete(FailureLog).where(FailureLog.created_at < cutoff))
