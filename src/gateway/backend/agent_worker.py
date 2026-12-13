"""Supervised loops that drain agent events and action delivery."""
from __future__ import annotations

import asyncio
from uuid import UUID

from sqlalchemy import update

from . import metrics
from .agent_common import logger
from .agent_delivery import deliver_next_action
from .agent_events import process_next_event, release_stale_locks
from .agent_llm import LLMRegistry
from .config import settings
from .models import AgentConversation


async def stale_conversation_timers(session, agent_id: int, internal_bot_id: UUID | None) -> None:
    """Invalidate queued work in dialogs the agent no longer serves."""
    condition = (AgentConversation.internal_bot_id.isnot(None) if internal_bot_id is None
                 else AgentConversation.internal_bot_id != internal_bot_id)
    await session.execute(update(AgentConversation).where(
        AgentConversation.agent_id == agent_id, condition,
    ).values(
        next_wake_at=None, schedule_version=AgentConversation.schedule_version + 1,
        context_version=AgentConversation.context_version + 1,
    ))


async def _loop(step, name: str) -> None:
    while True:
        metrics.heartbeat(name)
        try:
            worked = await step()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the loop must survive any single failure
            logger.exception("Agent worker step failed: %s", getattr(step, "__name__", step))
            worked = False
        if not worked:
            await asyncio.sleep(settings.worker_poll_seconds)


async def run_agent_worker(session_factory, bot_client) -> None:
    """Own the LLM clients and run the lock-release, event and delivery loops together."""
    registry = LLMRegistry(session_factory)
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(_loop(lambda: release_stale_locks(session_factory), "agent_locks"))
            group.create_task(_loop(lambda: process_next_event(session_factory, registry), "agent_events"))
            group.create_task(_loop(lambda: deliver_next_action(session_factory, bot_client), "agent_actions"))
    finally:
        await registry.aclose()
