"""Row-lock re-checks shared by the pass and delivery phases."""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from .models import AgentAction, AgentEvent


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
