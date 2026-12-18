"""Migration hygiene: historical revisions may not grow new dependencies on live metadata."""
import asyncio
import os
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import undefer

from alembic import command
from gateway.backend.config import settings
from gateway.backend.models import (
    Agent,
    AgentConfirmation,
    AgentConversation,
    AgentEvent,
    AgentPass,
    AgentTask,
    Bot,
    InternalBot,
)

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"

# These revisions predate the frozen-DDL rule and are kept for upgrade
# compatibility. New revisions must be written with explicit ``op.*`` calls.
LEGACY_METADATA_REVISIONS = {
    "0001_initial.py",
    "0004_notification_integrations.py",
    "0005_gateway_topology.py",
    "0007_kopatych_runs.py",
    "0011_agents.py",
    "0012_external_a2a_agents.py",
    "0015_bot_test_chats.py",
}


def test_new_migrations_do_not_import_live_models():
    offenders = set()
    for path in VERSIONS.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "gateway.backend.models" in text or "Base.metadata" in text:
            offenders.add(path.name)

    new_offenders = offenders - LEGACY_METADATA_REVISIONS
    assert not new_offenders, (
        "New migrations must use explicit op.* DDL instead of live ORM metadata: "
        f"{sorted(new_offenders)}"
    )


def migration_config(**kwargs):
    config = Config(str(VERSIONS.parents[1] / "alembic.ini"), **kwargs)
    config.set_main_option("script_location", str(VERSIONS.parent))
    return config


def test_offline_downgrade_locks_and_checks_data_before_destructive_revision():
    output = StringIO()
    command.downgrade(migration_config(output_buffer=output), "0025_dialog_context:0023_a2a_confirmations", sql=True)
    sql = output.getvalue()
    assert "BEGIN;" in sql and "COMMIT;" in sql
    assert sql.index("LOCK TABLE agent_tasks, agent_confirmations") < sql.index("Downgrade across 0024")
    assert sql.index("Downgrade across 0024") < sql.index("DELETE FROM agent_confirmations")
    assert sql.index("Downgrade across 0025") < sql.index("DROP COLUMN context_version")


@pytest.mark.parametrize(("preserve", "expected"), [
    ("active_input", "Downgrade across 0024 would discard"),
    ("recorded_input", "Downgrade across 0024 would discard"),
    ("stale_event", "Downgrade across 0025 would reactivate"),
    ("model_name", "Downgrade across 0026 would truncate"),
])
def test_postgres_downgrade_preserves_agent_state(monkeypatch, preserve, expected):
    url = os.environ.get("GATEWAY_TEST_MIGRATIONS_POSTGRES")
    if not url:
        pytest.skip("requires an isolated PostgreSQL database")
    monkeypatch.setattr(settings, "database_url", url)
    config = migration_config()
    command.upgrade(config, "head")
    bot_id, chat_id, internal_id, pause_id = (uuid4() for _ in range(4))
    conversation_id = f"{bot_id}:{chat_id}"
    task_id = f"task-{uuid4().hex}"
    with_pause = preserve == "recorded_input"
    with_input = with_pause or preserve == "active_input"

    async def seed_or_check(*, seed):
        engine = create_async_engine(url)
        sessions = async_sessionmaker(engine)
        try:
            async with sessions.begin() as session:
                if seed:
                    session.add(Bot(id=bot_id, name="Migration test"))
                    await session.flush()
                    session.add(InternalBot(id=internal_id, name="Migration test", botx_id=bot_id))
                    await session.flush()
                    agent = Agent(name="Migration test", internal_bot_id=internal_id, prompt="test")
                    session.add(agent)
                    await session.flush()
                    session.add(AgentConversation(
                        conversation_id=conversation_id, agent_id=agent.id, internal_bot_id=internal_id,
                        bot_id=bot_id, chat_id=chat_id, chat_type="personal", context_version=2,
                    ))
                    await session.flush()
                    session.add(AgentTask(
                        task_id=task_id, conversation_id=conversation_id, internal_bot_id=internal_id,
                        bot_id=bot_id, chat_id=chat_id, initiator_huid=str(uuid4()), text="test",
                        status="submitted" if preserve == "active_input" else "succeeded",
                        allow_input=with_input, context_version=2,
                    ))
                    await session.flush()
                    if with_pause:
                        session.add(AgentConfirmation(
                            task_id=task_id, pause_id=pause_id, external_system_id=1, bot_id=bot_id, chat_id=chat_id,
                            initiator_huid=str(uuid4()), response_type="text", decision_text="saved response",
                            expires_at=datetime.now(UTC) + timedelta(minutes=5),
                        ))
                    if preserve in {"stale_event", "model_name"}:
                        wake = AgentEvent(
                            conversation_id=conversation_id, source_key=task_id, kind="message", payload={},
                            context_version=1 if preserve == "stale_event" else 2,
                        )
                        session.add(wake)
                        await session.flush()
                        if preserve == "model_name":
                            session.add(AgentPass(
                                event_id=wake.id, conversation_id=conversation_id, prompt_revision=1,
                                model="m" * 255,
                            ))
                    return
                assert await session.scalar(text("SELECT version_num FROM alembic_version")) == (
                    ScriptDirectory.from_config(config).get_current_head()
                )
                task = await session.scalar(select(AgentTask).where(AgentTask.task_id == task_id))
                assert task.allow_input == with_input and task.context_version == 2
                if with_pause:
                    pause = await session.get(
                        AgentConfirmation, (task_id, pause_id), options=[undefer(AgentConfirmation.decision_text)],
                    )
                    assert pause.decision_text == "saved response"
                if preserve == "stale_event":
                    wake = await session.scalar(select(AgentEvent).where(AgentEvent.source_key == task_id))
                    assert wake.context_version == 1 and wake.status == "pending"
                if preserve == "model_name":
                    saved = await session.scalar(select(AgentPass.model).where(AgentPass.conversation_id == conversation_id))
                    assert saved == "m" * 255
                await session.delete(await session.get(InternalBot, internal_id))
                await session.delete(await session.get(Bot, bot_id))
        finally:
            await engine.dispose()

    asyncio.run(seed_or_check(seed=True))
    with pytest.raises(DBAPIError, match=expected):
        command.downgrade(config, "0023_a2a_confirmations")
    asyncio.run(seed_or_check(seed=False))
    command.downgrade(config, "0023_a2a_confirmations")
    command.upgrade(config, "head")
