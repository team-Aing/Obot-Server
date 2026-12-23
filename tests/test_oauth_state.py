"""Tests for app/oauth_state.py — OAuth state round-trip, expiry, and provider checks."""

from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import hash_token
from app.models import OAuthState, utcnow
from app.oauth_state import STATE_TTL, consume_state, create_state


@pytest.mark.anyio
async def test_create_and_consume_roundtrip(db: AsyncSession) -> None:
    raw = await create_state(db, "github")
    await db.commit()
    row = await consume_state(db, raw, "github")
    assert row.provider == "github"
    assert row.next_url is None
    assert row.user_id is None


@pytest.mark.anyio
async def test_create_stores_next_url(db: AsyncSession) -> None:
    raw = await create_state(db, "github", next_url="/dashboard")
    await db.commit()
    row = await consume_state(db, raw, "github")
    assert row.next_url == "/dashboard"


@pytest.mark.anyio
async def test_create_stores_user_id(db: AsyncSession) -> None:
    raw = await create_state(db, "github", user_id="u_abc")
    await db.commit()
    row = await consume_state(db, raw, "github")
    assert row.user_id == "u_abc"


@pytest.mark.anyio
async def test_consume_deletes_the_row(db: AsyncSession) -> None:
    raw = await create_state(db, "github")
    await db.commit()
    await consume_state(db, raw, "github")
    await db.commit()
    # second consume must fail — row is gone
    from app.errors import ApiError

    with pytest.raises(ApiError) as exc_info:
        await consume_state(db, raw, "github")
    assert exc_info.value.status == 400


@pytest.mark.anyio
async def test_consume_missing_state_is_400(db: AsyncSession) -> None:
    from app.errors import ApiError

    with pytest.raises(ApiError) as exc_info:
        await consume_state(db, "nonexistent_raw_token", "github")
    assert exc_info.value.status == 400


@pytest.mark.anyio
async def test_consume_wrong_provider_is_400(db: AsyncSession) -> None:
    from app.errors import ApiError

    raw = await create_state(db, "github")
    await db.commit()
    with pytest.raises(ApiError) as exc_info:
        await consume_state(db, raw, "wrong_provider")
    assert exc_info.value.status == 400


@pytest.mark.anyio
async def test_consume_expired_state_is_400(db: AsyncSession) -> None:
    from app.errors import ApiError

    raw = await create_state(db, "github")
    # Manually backdate the expires_at so it's in the past
    state = await db.get(OAuthState, hash_token(raw))
    assert state is not None
    state.expires_at = utcnow() - timedelta(seconds=1)
    await db.commit()

    with pytest.raises(ApiError) as exc_info:
        await consume_state(db, raw, "github")
    assert exc_info.value.status == 400


@pytest.mark.anyio
async def test_state_ttl_is_ten_minutes() -> None:
    assert STATE_TTL == timedelta(minutes=10)
