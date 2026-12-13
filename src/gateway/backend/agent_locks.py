"""Row-lock re-checks shared by the pass and delivery phases."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError

from .agent_common import _now, logger
from .config import settings
from .models import AgentAction, AgentEvent, AgentMessage, InternalBot


async def reset_conversation(session, conversation) -> None:
    """Invalidate decisions and queued work from before this transcript reset."""
    await session.execute(delete(AgentMessage).where(
        AgentMessage.conversation_id == conversation.conversation_id,
    ))
    conversation.context_version += 1
    conversation.schedule_version += 1
    conversation.reply_to_message_id = None
    conversation.next_wake_at = None
    conversation.initiator_huid = None
    conversation.initiator_name = None
    conversation.timezone = None


async def dialog_binding_matches(session, agent, conversation) -> bool:
    if agent is None or agent.internal_bot_id != conversation.internal_bot_id:
        return False
    if conversation.bot_id is None:
        return True
    return await session.scalar(select(InternalBot.botx_id).where(
        InternalBot.id == conversation.internal_bot_id,
    )) == conversation.bot_id


@asynccontextmanager
async def renew_event_lock(session_factory, event_id: int, token: UUID):
    async def renew():
        while True:
            await asyncio.sleep(settings.agent_lock_stale_seconds / 3)
            try:
                async with session_factory.begin() as session:
                    renewed = await session.scalar(update(AgentEvent).where(
                        AgentEvent.id == event_id, AgentEvent.lock_token == token,
                        AgentEvent.status == "processing",
                    ).values(locked_at=_now()).returning(AgentEvent.id))
                if renewed is None:
                    return
            except SQLAlchemyError:
                logger.warning("Could not renew agent event lock for event %s", event_id, exc_info=True)

    heartbeat = asyncio.create_task(renew())
    try:
        yield
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat


async def _locked_event(session, snapshot: dict, token: UUID) -> AgentEvent | None:
    """Re-check the lock before recording a decision; a stale lock was handed to another worker."""
    return await session.scalar(
        select(AgentEvent).where(
            AgentEvent.id == snapshot["event_id"], AgentEvent.lock_token == token,
            AgentEvent.status == "processing",
        ).with_for_update()
    )


async def _locked_action(session, snapshot: dict, token: UUID) -> AgentAction | None:
    return await session.scalar(
        select(AgentAction).where(
            AgentAction.id == snapshot["id"], AgentAction.lock_token == token, AgentAction.status == "processing",
        ).with_for_update()
    )
