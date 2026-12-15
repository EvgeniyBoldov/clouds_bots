"""Idempotent environment bootstrap and credential snapshot loading."""
import json
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gateway import db
from gateway.backend.config import settings
from gateway.backend.models import Base, Bot, InternalBot
from gateway.services.bootstrap import seed_bot_accounts
from gateway.services.bots import load_accounts


async def _database(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'bootstrap.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "engine", engine)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, sessions


def _item(bot_id, **overrides):
    return {
        "bot_id": str(bot_id),
        "name": "Configured bot",
        "cts_url": "https://cts.example.org",
        "secret_key": "secret-1",
        **overrides,
    }


async def test_seed_is_idempotent_across_replicas(tmp_path, monkeypatch):
    engine, sessions = await _database(tmp_path, monkeypatch)
    bot_id = uuid4()
    monkeypatch.setattr(
        settings, "bot_accounts_json", json.dumps([_item(bot_id)])
    )

    try:
        # Two sequential "replicas" both run the seed; the second must not duplicate.
        async with sessions.begin() as session:
            await seed_bot_accounts(session)
        async with sessions.begin() as session:
            await seed_bot_accounts(session)

        async with sessions() as session:
            bots = (await session.scalars(select(Bot))).all()
            internal = (await session.scalars(select(InternalBot))).all()
            assert len(bots) == len(internal) == 1
            assert bots[0].id == bot_id
            assert internal[0].id == bot_id
            assert internal[0].botx_id == bot_id
    finally:
        await engine.dispose()


async def test_seed_fills_incomplete_records_without_duplicating(tmp_path, monkeypatch):
    engine, sessions = await _database(tmp_path, monkeypatch)
    bot_id = uuid4()
    monkeypatch.setattr(
        settings, "bot_accounts_json", json.dumps([_item(bot_id)])
    )
    try:
        async with sessions.begin() as session:
            session.add(Bot(id=bot_id, name="incomplete", enabled=True))

        async with sessions.begin() as session:
            await seed_bot_accounts(session)

        async with sessions() as session:
            bots = (await session.scalars(select(Bot))).all()
            assert len(bots) == 1
            assert bots[0].name == "Configured bot"
            assert bots[0].cts_url == "https://cts.example.org"
            assert bots[0].secret_key == "secret-1"
    finally:
        await engine.dispose()


async def test_load_accounts_skips_disabled_and_incomplete_bots(tmp_path, monkeypatch):
    engine, sessions = await _database(tmp_path, monkeypatch)
    enabled, disabled, incomplete = uuid4(), uuid4(), uuid4()
    async with sessions.begin() as session:
        session.add_all([
            Bot(
                id=enabled, name="enabled", cts_url="https://cts.example.org",
                secret_key="secret",
            ),
            Bot(
                id=disabled, name="disabled", cts_url="https://cts.example.org",
                secret_key="secret", enabled=False,
            ),
            Bot(id=incomplete, name="incomplete", cts_url=None, secret_key=None),
        ])
    try:
        async with sessions() as session:
            accounts = await load_accounts(session)
        assert [account.id for account in accounts] == [enabled]
    finally:
        await engine.dispose()


def test_bootstrap_items_validate_the_json_shape(monkeypatch):
    import pytest

    from gateway.services.bootstrap import bootstrap_items

    monkeypatch.setattr(settings, "bot_accounts_json", "{")
    with pytest.raises(RuntimeError, match="valid JSON"):
        bootstrap_items()

    monkeypatch.setattr(settings, "bot_accounts_json", "{}")
    with pytest.raises(TypeError, match="JSON array"):
        bootstrap_items()

    monkeypatch.setattr(settings, "bot_accounts_json", "[]")
    assert bootstrap_items() == []


async def test_seed_takes_the_advisory_lock_on_postgres(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from gateway.services import bootstrap

    monkeypatch.setattr(
        bootstrap.db, "engine", SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
    )
    monkeypatch.setattr(bootstrap, "bootstrap_items", list)
    session = SimpleNamespace(execute=AsyncMock())
    await bootstrap.seed_bot_accounts(session)
    session.execute.assert_awaited_once()
    assert "pg_advisory_xact_lock" in str(session.execute.await_args.args[0])
