"""Lifecycle and credential scope for externally started work."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import db
from ..backend import credential_trace, secrets
from ..backend.a2a import a2a_tasks_url
from ..backend.a2a_run_token import RunCredentialError, build_task_credentials, normalize_entry
from ..backend.integrations import HandlerRequest
from ..backend.models import (
    Agent,
    AgentA2ATarget,
    BotSystemAccess,
    ExternalA2AAgent,
    Bot,
    InternalBot,
    Job,
    NotificationIntegration,
    NotificationToken,
    WorkRequest,
)
from ..backend.work_requests import credentials_for_submission, find_chat_work
from ..bots.base import get_template
from ..schemas import CreateChatRequest, StartWorkRequest
from .messages import allows_notification

# Re-exported for existing imports; the implementation lives in the lower layer.
__all__ = [
    "WorkContext",
    "context_for_message",
    "credentials_for_submission",
    "find_chat_work",
    "public_status",
    "start",
]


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


async def _outbound_route(session, internal: InternalBot, slug: str | None = None) -> tuple[int, str]:
    agent = await session.scalar(select(Agent).where(Agent.internal_bot_id == internal.id))
    if agent is None:
        raise HTTPException(409, "Configure a Bearer A2A connection for the work bot's agent")
    allowed_systems = select(ExternalA2AAgent.integration_id).join(AgentA2ATarget).where(
        AgentA2ATarget.agent_id == agent.id,
    )
    route = select(NotificationIntegration).join(
        BotSystemAccess, BotSystemAccess.system_id == NotificationIntegration.id,
    ).where(
        BotSystemAccess.internal_bot_id == internal.id, BotSystemAccess.enabled,
        BotSystemAccess.auth_type == "bearer", BotSystemAccess.token.is_not(None),
        NotificationIntegration.protocol == "a2a", NotificationIntegration.outbound_url.is_not(None),
        NotificationIntegration.id.in_(allowed_systems) if agent.a2a_targets_configured
        else NotificationIntegration.id == agent.planner_system_id,
    )
    if slug is not None:
        route = route.where(NotificationIntegration.slug == slug)
    systems = (await session.scalars(route.limit(2))).all()
    if not systems:
        raise HTTPException(409, "Configure a Bearer A2A connection for the work bot's agent")
    if len(systems) > 1:
        raise HTTPException(409, "Specify a2a_system_slug to select the A2A system for this work")
    system, = systems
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
    entries = [
        credential_trace.credential_fields(entry.source_slug, entry.auth_type, entry.payload)
        for entry in request.credentials
    ] if credential_trace.enabled() else []
    credential_trace.trace(
        "gateway_work_request", route="/api/v1/work-requests", launch_key=request.launch_key,
        bot_id=token.bot_id if token else None, integration_id=token.integration_id if token else None,
        member_roles=[user.role for user in request.users], credentials=entries,
    )
    if token is None:
        raise HTTPException(401, "Integration token required")
    if token.bot_id is None:
        raise HTTPException(422, "A route-scoped token is required")
    if request.bot_id is not None and request.bot_id != token.bot_id:
        raise HTTPException(403, "bot_id does not match the token's BotX route")
    job_id = None
    async with db.Session.begin() as session:
        if not await allows_notification(session, token, token.bot_id, None, user_targeted=True):
            raise HTTPException(403, "System is not authorized to act on this BotX")
        chat_parameters = request.model_dump(mode="json", include={"chat_name", "users"})
        parameters = dict(chat_parameters)
        if request.a2a_system_slug is not None:
            parameters["a2a_system_slug"] = request.a2a_system_slug
        lookup = select(WorkRequest).where(
            WorkRequest.integration_id == token.integration_id,
            WorkRequest.launch_key == request.launch_key,
        )
        work = await session.scalar(lookup)
        if work is None:
            bot = await session.get(Bot, token.bot_id)
            internal = await session.scalar(select(InternalBot).where(InternalBot.botx_id == token.bot_id))
            if not bot or not bot.enabled or not bot.cts_url or not bot.secret_key:
                raise HTTPException(404, "Bot not found or not connected")
            if internal is None or not internal.groups_enabled:
                raise HTTPException(409, "The internal bot does not support group work")
            chat = CreateChatRequest.model_validate(chat_parameters)
            registration = get_template(internal.template_id)
            if registration is not None:
                chat = registration.bot_class().prepare_work_chat(request.external_id, chat)
            system_id, url = await _outbound_route(session, internal, request.a2a_system_slug)
            work = WorkRequest(
                integration_id=token.integration_id, internal_bot_id=internal.id, bot_id=token.bot_id,
                launch_key=request.launch_key, external_id=request.external_id, parameters=parameters,
                a2a_system_id=system_id, a2a_url=url, credentials=_encrypt_credentials(request),
            )
            try:
                async with session.begin_nested():
                    session.add(work)
                    await session.flush()
                    job = Job(
                        bot_id=token.bot_id, chat_id=work.id, notification_token_id=token.id,
                        payload={
                            "kind": "create_chat", "bot_id": str(token.bot_id),
                            "work_request_id": str(work.id), "request": chat.model_dump(mode="json"),
                        },
                    )
                    session.add(job)
                    await session.flush()
                    job_id = job.id
            except IntegrityError as exc:
                # Only a launch_key race is retried; FK/CHECK violations must surface.
                if "launch_key" not in str(getattr(exc, "orig", exc)).lower():
                    raise
                work = await session.scalar(lookup)
                if work is None:
                    raise
        if (work.bot_id, work.external_id, work.parameters) != (
            token.bot_id, request.external_id, parameters
        ):
            raise HTTPException(409, "Launch key is already bound to another request")
        result = public_status(work)
        system_id = work.a2a_system_id
    credential_trace.trace(
        "gateway_work_committed", http_status=202, work_request_id=result["request_id"],
        job_id=job_id, reused=job_id is None, status=result["status"], chat_id=result["chat_id"],
        a2a_integration_id=system_id, submitted_credentials=entries,
    )
    return result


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
