"""Lifecycle and credential scope for externally started work."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import undefer

from .. import db
from ..backend import secrets
from ..backend.a2a_run_token import RunCredentialError, build_task_credentials, normalize_entry
from ..backend.integrations import HandlerRequest
from ..backend.models import (
    Agent,
    AgentTask,
    Bot,
    InternalBot,
    Job,
    NotificationIntegration,
    NotificationToken,
    WorkRequest,
)
from ..bots.base import get_template
from ..schemas import CreateChatRequest, StartWorkRequest
from .messages import allows_notification


@dataclass(frozen=True)
class WorkContext:
    request_id: UUID
    external_id: str
    status: str
    members: list[dict]


def public_status(work: WorkRequest) -> dict:
    return {
        "request_id": work.id,
        "status": work.status,
        "chat_id": work.chat_id,
        "error": work.error,
    }


async def _outbound_route(session, internal: InternalBot) -> tuple[int, str]:
    from ..backend.agents import a2a_tasks_url

    agent = await session.scalar(select(Agent).where(Agent.internal_bot_id == internal.id))
    system_id = (agent.external_system_id or internal.external_system_id) if agent else None
    system = await session.get(NotificationIntegration, system_id) if system_id else None
    if (
        not system or system.protocol != "a2a" or not system.outbound_url
        or system.outbound_auth_type != "bearer" or not system.outbound_token
    ):
        raise HTTPException(409, "Configure a Bearer A2A connection for the work bot's agent")
    try:
        url = a2a_tasks_url(system.outbound_url, allow_custom_path=True)
    except ValueError as exc:
        raise HTTPException(409, "Invalid A2A connection URL") from exc
    if not url.startswith("https://") or not system.verify_tls or secrets.settings.skip_external_tls_verification:
        raise HTTPException(409, "Work credentials require a verified HTTPS A2A connection")
    return system.id, url


def _encrypt_credentials(request: StartWorkRequest) -> str:
    if not secrets.settings.secret_encryption_key:
        raise HTTPException(503, "Work credential encryption is unavailable")
    try:
        entries = [normalize_entry(entry.model_dump()) for entry in request.credentials]
        # Validate the size and uniqueness against the same contract as the sender.
        build_task_credentials(integration_token="validation", task_id="validation", entries=entries)
        return secrets.encrypt(json.dumps(entries))
    except RunCredentialError as exc:
        raise HTTPException(422, "Invalid work credentials") from exc
    except (ValueError, TypeError, RecursionError) as exc:
        raise HTTPException(503, "Work credential encryption is unavailable") from exc


async def start(request: StartWorkRequest, token: NotificationToken | None) -> dict:
    if token is None:
        raise HTTPException(401, "Integration token required")
    if token.bot_id is None:
        raise HTTPException(422, "A route-scoped token is required")
    if request.bot_id is not None and request.bot_id != token.bot_id:
        raise HTTPException(403, "bot_id does not match the token's BotX route")
    async with db.Session.begin() as session:
        if not await allows_notification(session, token, token.bot_id, None, user_targeted=True):
            raise HTTPException(403, "System is not authorized to act on this BotX")
        parameters = request.model_dump(mode="json", include={"chat_name", "users"})
        lookup = select(WorkRequest).where(
            WorkRequest.integration_id == token.integration_id,
            WorkRequest.launch_key == request.launch_key,
        )
        work = await session.scalar(lookup)
        if work is None:
            bot = await session.get(Bot, token.bot_id)
            internal = await session.scalar(select(InternalBot).where(InternalBot.botx_id == token.bot_id))
            registration = get_template(internal.template_id) if internal else None
            if not bot or not bot.enabled or not bot.cts_url or not bot.secret_key:
                raise HTTPException(404, "Bot not found or not connected")
            if not registration or not internal.groups_enabled or not registration.bot_class.supports_work:
                raise HTTPException(409, "The internal bot does not support group work")
            chat = registration.bot_class().prepare_work_chat(
                request.external_id, CreateChatRequest.model_validate(parameters)
            )
            system_id, url = await _outbound_route(session, internal)
            work = WorkRequest(
                integration_id=token.integration_id, internal_bot_id=internal.id, bot_id=token.bot_id,
                launch_key=request.launch_key, external_id=request.external_id, parameters=parameters,
                a2a_system_id=system_id, a2a_url=url, credentials=_encrypt_credentials(request),
            )
            try:
                async with session.begin_nested():
                    session.add(work)
                    await session.flush()
                    session.add(Job(
                        bot_id=token.bot_id, chat_id=work.id, notification_token_id=token.id,
                        payload={
                            "kind": "create_chat", "bot_id": str(token.bot_id),
                            "work_request_id": str(work.id), "request": chat.model_dump(mode="json"),
                        },
                    ))
            except IntegrityError:
                work = await session.scalar(lookup)
                if work is None:
                    raise
        if (work.bot_id, work.external_id, work.parameters) != (
            token.bot_id, request.external_id, parameters
        ):
            raise HTTPException(409, "Launch key is already bound to another request")
        return public_status(work)


async def find_chat_work(session, bot_id: UUID, chat_id: UUID) -> WorkRequest | None:
    return await session.scalar(select(WorkRequest).where(
        WorkRequest.bot_id == bot_id, WorkRequest.chat_id == chat_id,
    ))


async def context_for_message(request: HandlerRequest) -> WorkContext | None:
    if request.chat_type != "group" or not request.internal_bot_id:
        return None
    async with db.Session() as session:
        work = await find_chat_work(session, UUID(request.bot_id), UUID(request.chat_id))
        if work is not None and work.internal_bot_id == UUID(request.internal_bot_id):
            return WorkContext(work.id, work.external_id, work.status, work.members)
    return None


async def close(request: HandlerRequest, authorize: Callable[[list[dict], str], bool]) -> str:
    if request.chat_type != "group" or not request.internal_bot_id:
        return "Работы доступны в чате заявки."
    async with db.Session.begin() as session:
        work = await session.scalar(select(WorkRequest).where(
            WorkRequest.bot_id == UUID(request.bot_id), WorkRequest.chat_id == UUID(request.chat_id),
            WorkRequest.internal_bot_id == UUID(request.internal_bot_id),
        ).with_for_update())
        if work is None or not authorize(work.members, request.user_id):
            return "Закрыть работы может только уполномоченный участник."
        if work.status == "closed":
            return "Работы уже закрыты."
        if work.status != "active":
            return "Работы ещё не активны."
        work.status = "closed"
        work.closed_at = datetime.now(UTC)
    return "Работы закрыты."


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
