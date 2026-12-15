"""Retention: the inbound deduplication cache expires without touching history."""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway.backend import metrics
from gateway.backend.config import settings
from gateway.backend.models import Base, InboundEvent
from gateway.runtime.retention import cleanup_inbound_events


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


async def _setup(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'retention.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, sessions


async def test_cleanup_expires_only_rows_older_than_the_window(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "inbound_event_retention_seconds", 3600)
    engine, sessions = await _setup(tmp_path)
    now = datetime.now(UTC)
    try:
        async with sessions.begin() as session:
            session.add_all([
                InboundEvent(
                    bot_id=uuid4(), chat_id=uuid4(), message_id="old-1",
                    payload={}, created_at=now - timedelta(hours=2),
                ),
                InboundEvent(
                    bot_id=uuid4(), chat_id=uuid4(), message_id="old-2",
                    payload={}, created_at=now - timedelta(hours=3),
                ),
                InboundEvent(
                    bot_id=uuid4(), chat_id=uuid4(), message_id="fresh",
                    payload={}, created_at=now,
                ),
            ])

        deleted = await cleanup_inbound_events(sessions, now=now, batch_size=1)
        assert deleted == 2

        async with sessions() as session:
            remaining = (await session.scalars(select(InboundEvent.message_id))).all()
        assert remaining == ["fresh"]
    finally:
        await engine.dispose()


async def test_cleanup_records_a_metric_and_is_a_noop_when_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "inbound_event_retention_seconds", 60)
    engine, sessions = await _setup(tmp_path)
    try:
        before = metrics.RETENTION_DELETED.labels(table="inbound_events")._value.get()
        assert await cleanup_inbound_events(sessions) == 0
        assert metrics.RETENTION_DELETED.labels(table="inbound_events")._value.get() == before

        async with sessions.begin() as session:
            session.add(InboundEvent(
                bot_id=uuid4(), chat_id=uuid4(), message_id="stale",
                payload={}, created_at=datetime.now(UTC) - timedelta(hours=1),
            ))
        assert await cleanup_inbound_events(sessions) == 1
        assert metrics.RETENTION_DELETED.labels(table="inbound_events")._value.get() == before + 1
    finally:
        await engine.dispose()



async def test_periodic_cleanup_records_heartbeats(monkeypatch):
    import asyncio

    from gateway.runtime import retention

    calls = {"n": 0}

    async def cleanup(_factory):
        calls["n"] += 1
        return 0

    sleeps = {"n": 0}

    async def paced_sleep(_delay):
        sleeps["n"] += 1
        if sleeps["n"] > 1:
            raise asyncio.CancelledError

    heartbeats = []
    monkeypatch.setattr(retention, "cleanup_inbound_events", cleanup)
    monkeypatch.setattr(retention.metrics, "heartbeat", heartbeats.append)
    monkeypatch.setattr(retention.asyncio, "sleep", paced_sleep)

    with pytest.raises(asyncio.CancelledError):
        await retention.cleanup_inbound_events_periodically(object())
    assert calls["n"] == 2
    assert heartbeats == ["retention", "retention"]


async def test_periodic_cleanup_logs_errors_and_reraises_cancellation(monkeypatch, caplog):
    import asyncio
    import logging

    from gateway.runtime import retention

    async def sleep(_delay):
        raise asyncio.CancelledError

    monkeypatch.setattr(retention.asyncio, "sleep", sleep)

    async def broken(_factory):
        raise RuntimeError("db down")

    monkeypatch.setattr(retention, "cleanup_inbound_events", broken)
    # The loop must survive the error and then stop on cancellation.
    with (
        caplog.at_level(logging.ERROR, logger="gateway"),
        pytest.raises(asyncio.CancelledError),
    ):
        await retention.cleanup_inbound_events_periodically(object())
    assert "retention failed" in caplog.text.lower()

    async def cancelled(_factory):
        raise asyncio.CancelledError

    monkeypatch.setattr(retention, "cleanup_inbound_events", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await retention.cleanup_inbound_events_periodically(object())
