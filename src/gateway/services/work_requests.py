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
from ..backend.a2a_run_token import RunCredentialError, build_task_credentials, normalize_entry
from ..backend.integrations import HandlerRequest
from ..backend.models import Job, NotificationToken, WorkRequest
from ..backend.work_requests import credentials_for_submission, find_chat_work
from ..bots.base import get_template
from ..schemas import CreateChatRequest, StartWorkRequest
from .messages import require_botx, resolve_internal_target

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


def _encrypt_credentials(request: StartWorkRequest) -> str | None:
    if not request.credentials:
        return None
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
        bot_slug=request.bot_slug, integration_id=token.integration_id if token else None,
        member_roles=[user.role for user in request.users], credentials=entries,
    )
    if token is None:
        raise HTTPException(401, "Integration token required")
    job_id = None
    async with db.Session.begin() as session:
        internal = await resolve_internal_target(session, token, request.bot_slug)
        parameters = request.model_dump(mode="json", include={"chat_name", "users"})
        lookup = select(WorkRequest).where(
            WorkRequest.integration_id == token.integration_id,
            WorkRequest.launch_key == request.launch_key,
        )
        work = await session.scalar(lookup)
        if work is None:
            if not internal.groups_enabled:
                raise HTTPException(409, "Group chats are disabled for this internal bot")
            bot = await require_botx(session, internal.botx_id)
            chat = CreateChatRequest.model_validate(parameters)
            registration = get_template(internal.template_id)
            if registration is not None:
                chat = registration.bot_class().prepare_work_chat(request.external_id, chat)
            work = WorkRequest(
                integration_id=token.integration_id, internal_bot_id=internal.id, bot_id=bot.id,
                launch_key=request.launch_key, external_id=request.external_id, parameters=parameters,
                credentials=_encrypt_credentials(request),
            )
            try:
                async with session.begin_nested():
                    session.add(work)
                    await session.flush()
                    job = Job(
                        bot_id=bot.id, chat_id=work.id, notification_token_id=token.id,
                        payload={
                            "kind": "create_chat", "bot_id": str(bot.id), "internal_bot_id": str(internal.id),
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
        if (work.internal_bot_id, work.external_id, work.parameters) != (
            internal.id, request.external_id, parameters
        ):
            raise HTTPException(409, "Launch key is already bound to another request")
        result = public_status(work)
    credential_trace.trace(
        "gateway_work_committed", http_status=202, work_request_id=result["request_id"],
        job_id=job_id, reused=job_id is None, status=result["status"], chat_id=result["chat_id"],
        submitted_credentials=entries,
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
