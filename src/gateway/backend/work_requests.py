"""Work-request lookups used by the agent runtime (lower layer, no services import)."""
from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import undefer

from . import secrets
from .a2a_run_token import RunCredentialError
from .models import AgentTask, WorkRequest


async def find_chat_work(session, bot_id: UUID, chat_id: UUID) -> WorkRequest | None:
    return await session.scalar(select(WorkRequest).where(
        WorkRequest.bot_id == bot_id, WorkRequest.chat_id == chat_id,
    ))


async def credentials_for_submission(
    session_factory, task: AgentTask, system_id: int, url: str,
) -> list[dict]:
    async with session_factory.begin() as session:
        work = await session.get(
            WorkRequest, task.work_request_id,
            options=[undefer(WorkRequest.credentials)], with_for_update=True,
        )
        if (
            work is None or work.status != "active" or work.bot_id != task.bot_id
            or work.internal_bot_id != task.internal_bot_id or work.chat_id != task.chat_id
        ):
            raise RunCredentialError("Работы завершены или недоступны.")
        if (work.a2a_system_id, work.a2a_url) != (system_id, url):
            raise RunCredentialError("Подключение A2A не разрешено для этих работ.")
        try:
            if not work.credentials.startswith(secrets.PREFIX):
                raise ValueError("Invalid encrypted storage")
            entries = json.loads(secrets.decrypt(work.credentials))
            if not isinstance(entries, list) or not entries:
                raise ValueError("Missing work credentials")
            return entries
        except (ValueError, RuntimeError, TypeError) as exc:
            raise RunCredentialError("Креденшелы работ недоступны.") from exc
