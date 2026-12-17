"""Deterministic properties of the isolated Control session store."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gateway.app.db.base import Base
from gateway.app.services import store
from gateway.app.models.entities import ControlSessionModel


@pytest.fixture
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_control_session_is_hashed_reusable_and_revocable(db) -> None:
    now = datetime.now(timezone.utc)
    raw = "opaque-session-token"
    async with db() as session:
        await store.create_control_session(
            session, token=raw, user_id="operator", created_at=now,
            expires_at=now + timedelta(hours=1),
        )
        row = (await session.get(ControlSessionModel, store.hash_token(raw)))
        assert row is not None
        assert row.token_hash != raw
        assert await store.get_control_session(
            session, raw, now=now + timedelta(seconds=1),
            idle_deadline=now - timedelta(seconds=1),
        )
        assert await store.revoke_control_session(session, raw, now=now + timedelta(seconds=2))
        assert await store.get_control_session(
            session, raw, now=now + timedelta(seconds=3),
            idle_deadline=now,
        ) is None


@pytest.mark.asyncio
async def test_control_session_enforces_absolute_and_idle_expiry(db) -> None:
    now = datetime.now(timezone.utc)
    async with db() as session:
        await store.create_control_session(
            session, token="idle-token", user_id="operator", created_at=now,
            expires_at=now + timedelta(minutes=5),
        )
        assert await store.get_control_session(
            session, "idle-token", now=now + timedelta(minutes=2),
            idle_deadline=now + timedelta(minutes=1),
        ) is None
        await store.create_control_session(
            session, token="absolute-token", user_id="operator", created_at=now,
            expires_at=now + timedelta(minutes=1),
        )
        assert await store.get_control_session(
            session, "absolute-token", now=now + timedelta(minutes=2),
            idle_deadline=now,
        ) is None
