"""Notification queueing and the authorization rules around it."""
import logging
import uuid

from fastapi import HTTPException
from sqlalchemy import select

from .. import db
from ..backend.botx_client import BotXClientError
from ..backend.chats import personal_chat_for_user
from ..backend.models import (
    Bot,
    Chat,
    Job,
    KopatychRun,
    NotificationRoute,
    NotificationToken,
)
from ..schemas import SendMessageRequest
from .identity import botx_user_huid, resolve_botx_user_by_email

logger = logging.getLogger("gateway")


async def allows_notification(
    session,
    token: NotificationToken,
    bot_id: uuid.UUID,
    chat_id: uuid.UUID | None,
    *,
    user_targeted: bool = False,
):
    if token.bot_id is not None and token.bot_id != bot_id:
        return False
    route = await session.get(NotificationRoute, (token.integration_id, bot_id))
    if not route:
        return False
    if user_targeted:
        # Fail closed: a user-targeted delivery may land in any personal chat,
        # so it is only allowed when the route has no chat allowlist.
        return not route.chat_ids
    return not route.chat_ids or str(chat_id) in route.chat_ids


async def authorize_run(session, token: NotificationToken, run_id: uuid.UUID) -> KopatychRun:
    run = await session.scalar(select(KopatychRun).where(
        KopatychRun.run_id == run_id,
        KopatychRun.external_system_id == token.integration_id,
        KopatychRun.terminal.is_(False),
    ))
    if not run:
        raise HTTPException(404, "Run not found")
    if token.bot_id is not None and token.bot_id != run.bot_id:
        raise HTTPException(403, "Token is not authorized for this bot")
    return run


async def enqueue_message(req: SendMessageRequest, token: NotificationToken | None):
    """Поставить уведомление в очередь. Доставка — только в личный чат с ботом.

    Адресат всегда пользователь: `chat_id` должен быть известным шлюзу личным
    чатом этого бота, `run_id` адресует автора поручения, `user_huid`/`email` —
    конкретного пользователя.
    """
    async with db.Session.begin() as session:
        recipient_huid = req.user_huid
        if req.run_id is not None:
            if token is None:
                raise HTTPException(401, "Integration token required")
            run = await authorize_run(session, token, req.run_id)
            if req.bot_id is not None and req.bot_id != run.bot_id:
                raise HTTPException(403, "bot_id does not match the assignment's bot")
            bot_id = run.bot_id
            # Уведомление по поручению уходит его автору в личный чат с ботом.
            try:
                recipient_huid = uuid.UUID(run.sender_id)
            except ValueError as exc:
                raise HTTPException(409, "Assignment has no valid author HUID") from exc
        else:
            bot_id = req.bot_id or (token.bot_id if token else None)
        user_targeted = req.email is not None or recipient_huid is not None
        if bot_id is None:
            raise HTTPException(
                422, "bot_id is required unless the token is scoped to a BotX route"
            )
        if token and not await allows_notification(
            session, token, bot_id, req.chat_id, user_targeted=user_targeted,
        ):
            raise HTTPException(403, "System is not authorized to send to this BotX and chat")
        record = await session.get(Bot, bot_id)
        if not record or not record.enabled or not record.cts_url or not record.secret_key:
            raise HTTPException(404, "Bot not found or not connected")
        if req.chat_id is not None:
            chat_type = await session.scalar(select(Chat.chat_type).where(
                Chat.bot_id == bot_id, Chat.chat_id == req.chat_id,
            ))
            if chat_type is None:
                raise HTTPException(404, "Chat is not known to this bot")
            if chat_type != "personal":
                raise HTTPException(
                    422, "Notifications are delivered only to personal chats with the bot"
                )
        if req.email is not None:
            try:
                resolved = await resolve_botx_user_by_email(record, req.email)
            except BotXClientError as exc:
                raise HTTPException(502, "Could not resolve user through BotX") from exc
            if resolved is None:
                raise HTTPException(404, "User not found on this eXpress server")
            recipient_huid = botx_user_huid(resolved)
        if recipient_huid is not None:
            try:
                target_chat_id = await personal_chat_for_user(session, record, recipient_huid)
            except BotXClientError as exc:
                raise HTTPException(
                    502, "Could not resolve a personal chat with this user on CTS"
                ) from exc
        else:
            target_chat_id = req.chat_id
        payload = {"text": req.text, "kind": "notification"}
        if req.run_id is not None:
            payload["run_id"] = str(req.run_id)
        if recipient_huid is not None:
            payload["user_huid"] = str(recipient_huid)
        job = Job(
            bot_id=bot_id,
            chat_id=target_chat_id,
            payload=payload,
            notification_token_id=token.id if token else None,
        )
        session.add(job)
        await session.flush()
        job_id, job_status = job.id, job.status
        logger.info(
            "Notification job %s accepted for bot %s chat %s%s",
            job_id, bot_id, target_chat_id,
            f" (user {recipient_huid})" if recipient_huid is not None else "",
        )
    response = {"job_id": job_id, "status": job_status}
    if recipient_huid is not None:
        response["user_huid"] = str(recipient_huid)
        response["chat_id"] = str(target_chat_id)
    return response
