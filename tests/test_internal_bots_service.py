"""Validation helpers for internal bots: templates, connections and agents."""
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db
from gateway.backend.models import (
    Agent,
    Base,
    Bot,
    BotTestChat,
    InternalBot,
    NotificationIntegration,
)
from gateway.schemas import InternalBotRequest
from gateway.services import internal_bots


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


@pytest.fixture
async def world(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'internal-bots.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    bot_id, internal_id = uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions.begin() as session:
        session.add(Bot(id=bot_id, name="BotX"))
        session.add(InternalBot(id=internal_id, name="Handler", template_id="echo"))
        session.add(NotificationIntegration(name="System", description=""))
    try:
        yield {
            "engine": engine, "sessions": sessions,
            "bot_id": bot_id, "internal_id": internal_id,
        }
    finally:
        await engine.dispose()


async def record(world, internal_id=None) -> InternalBot:
    async with world["sessions"]() as session:
        return await session.get(InternalBot, internal_id or world["internal_id"])


def bot_request(**overrides) -> InternalBotRequest:
    values = {"name": "Handler", "template_id": "echo", "groups_enabled": True}
    values.update(overrides)
    return InternalBotRequest.model_validate(values)


def test_update_internal_settings_validates_and_syncs_history():
    row = InternalBot(name="Old", template_id="echo")
    with pytest.raises(HTTPException) as invalid:
        internal_bots.update_internal_settings(row, bot_request(name="   "))
    assert invalid.value.status_code == 422

    with pytest.raises(HTTPException) as template:
        internal_bots.update_internal_settings(row, bot_request(template_id="missing"))
    assert template.value.status_code == 422

    # A legacy template already stored on the row may keep its identifier.
    legacy = InternalBot(name="Old", template_id="legacy")
    internal_bots.update_internal_settings(legacy, bot_request(template_id="legacy"))
    assert legacy.template_id == "legacy"

    internal_bots.update_internal_settings(row, bot_request(
        name=" New ", template_id="example", groups_enabled=False,
    ))
    assert row.name == "New" and row.template_id == "example"
    assert row.groups_enabled is False and row.group_history_enabled is False


async def test_validate_connection_reports_missing_and_busy_bots(world):
    async with world["sessions"].begin() as session:
        await internal_bots.validate_internal_bot_connection(session, None)
        with pytest.raises(HTTPException) as missing:
            await internal_bots.validate_internal_bot_connection(session, uuid.uuid4())
        assert missing.value.status_code == 404

    other_id = uuid.uuid4()
    async with world["sessions"].begin() as session:
        (await session.get(InternalBot, world["internal_id"])).botx_id = world["bot_id"]
        await session.flush()
        with pytest.raises(HTTPException) as busy:
            await internal_bots.validate_internal_bot_connection(
                session, world["bot_id"], uuid.uuid4(),
            )
        assert busy.value.status_code == 409
        await internal_bots.validate_internal_bot_connection(
            session, world["bot_id"], world["internal_id"],
        )
        with pytest.raises(HTTPException):
            await internal_bots.validate_internal_bot_connection(
                session, world["bot_id"], other_id,
            )


async def test_update_system_requires_an_existing_integration(world):
    row = await record(world)
    async with world["sessions"].begin() as session:
        await internal_bots.update_internal_bot_system(session, row, bot_request())
        assert row.external_system_id is None

        with pytest.raises(HTTPException) as missing:
            await internal_bots.update_internal_bot_system(session, row, bot_request(
                external_system_id=9999,
            ))
        assert missing.value.status_code == 404

        system_id = (await session.execute(
            text("SELECT id FROM notification_integrations")
        )).scalar()
        await internal_bots.update_internal_bot_system(session, row, bot_request(
            external_system_id=system_id,
        ))
        assert row.external_system_id == system_id

        await internal_bots.update_internal_bot_system(session, row, bot_request(
            external_system_id=None,
        ))
        assert row.external_system_id is None


async def test_update_agent_attaches_swaps_and_detaches(world, monkeypatch):
    stale = AsyncMock()
    monkeypatch.setattr(internal_bots.agents, "stale_conversation_timers", stale)

    async with world["sessions"].begin() as session:
        current = Agent(name="Current", internal_bot_id=world["internal_id"], prompt="")
        free = Agent(name="Free", prompt="")
        taken = Agent(name="Taken", internal_bot_id=uuid.uuid4(), prompt="")
        session.add_all([current, free, taken])
        await session.flush()
        current_id, free_id, taken_id = current.id, free.id, taken.id
        row = await session.get(InternalBot, world["internal_id"])

        await internal_bots.update_internal_bot_agent(session, row, bot_request())
        assert (await session.get(Agent, current_id)).internal_bot_id == row.id

        await internal_bots.update_internal_bot_agent(
            session, row, bot_request(agent_id=current_id),
        )
        assert (await session.get(Agent, current_id)).internal_bot_id == row.id

        with pytest.raises(HTTPException) as missing:
            await internal_bots.update_internal_bot_agent(session, row, bot_request(agent_id=9999))
        assert missing.value.status_code == 404

        with pytest.raises(HTTPException) as taken_failure:
            await internal_bots.update_internal_bot_agent(
                session, row, bot_request(agent_id=taken_id),
            )
        assert taken_failure.value.status_code == 409

        await internal_bots.update_internal_bot_agent(
            session, row, bot_request(agent_id=free_id),
        )
        assert (await session.get(Agent, current_id)).internal_bot_id is None
        assert (await session.get(Agent, free_id)).internal_bot_id == row.id
        stale.assert_awaited_once_with(session, current_id, None)

        await internal_bots.update_internal_bot_agent(
            session, row, bot_request(agent_id=None),
        )
        assert (await session.get(Agent, free_id)).internal_bot_id is None


async def test_require_test_chat_checks_ownership(world):
    chat_id = uuid.uuid4()
    async with world["sessions"].begin() as session:
        with pytest.raises(HTTPException) as missing:
            await internal_bots.require_test_chat(session, world["internal_id"], chat_id)
        assert missing.value.status_code == 404

        session.add(BotTestChat(id=chat_id, internal_bot_id=uuid.uuid4()))
        await session.flush()
        with pytest.raises(HTTPException) as foreign:
            await internal_bots.require_test_chat(session, world["internal_id"], chat_id)
        assert foreign.value.status_code == 404

        (await session.get(BotTestChat, chat_id)).internal_bot_id = world["internal_id"]
        chat = await internal_bots.require_test_chat(session, world["internal_id"], chat_id)
        assert chat.id == chat_id
