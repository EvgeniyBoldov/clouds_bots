"""Chat history and notification operations."""
import logging
import uuid

from fastapi import HTTPException
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import raiseload

from .. import db
from ..backend.agent_events import conversation_key
from ..backend.agent_locks import reset_conversation
from ..backend.botx_client import BotXClientError
from ..backend.chats import lock_chat, personal_chat_for_user
from ..backend.integrations import HandlerRequest
from ..backend.models import (
    AgentConversation,
    Bot,
    BotSystemAccess,
    BotTestChat,
    Chat,
    ChatHistoryReset,
    InboundEvent,
    InternalBot,
    Job,
    KopatychRun,
    Message,
    NotificationRoute,
    NotificationToken,
    UserGrant,
)
from ..schemas import SendMessageRequest
from .identity import botx_user_huid, resolve_botx_user_by_email

logger = logging.getLogger("gateway")


async def clear_chat_history(request: HandlerRequest) -> str:
    bot_id, chat_id = uuid.UUID(request.bot_id), uuid.UUID(request.chat_id)
    confirmation = "История чата на платформе очищена."
    job_id = request.metadata.get("job_id")
    async with db.Session.begin() as session:
        # In a personal chat the ingress already required a "use" grant before
        # the message was queued, so the command needs no second check here.
        if request.chat_type == "group":
            if request.internal_bot_id is None:
                return "У вас нет права очищать историю этого чата."
            grant = await session.scalar(select(UserGrant.id).where(
                UserGrant.internal_bot_id == uuid.UUID(request.internal_bot_id),
                UserGrant.user_id == request.user_id,
                UserGrant.permission == "use",
            ).limit(1))
            if grant is None:
                return "У вас нет права очищать историю этого чата."

        await lock_chat(session, bot_id, chat_id)
        reset = await session.get(ChatHistoryReset, (bot_id, chat_id))
        if reset is not None and job_id:
            if job_id == reset.job_id:
                return confirmation
            if job_id < reset.job_id:
                return "История уже очищена более поздней командой."

        test_chat = request.metadata.get("test_chat", False)
        inbound = None
        if test_chat:
            chat = await session.get(BotTestChat, chat_id, with_for_update=True)
            if chat is None or chat.internal_bot_id != bot_id:
                # The test chat was deleted or belongs to another bot: there is
                # nothing to clear, so do not claim success.
                return "История чата не найдена."
        else:
            inbound = await session.scalar(select(InboundEvent).where(
                InboundEvent.bot_id == bot_id, InboundEvent.chat_id == chat_id,
                InboundEvent.message_id == request.message_id,
            ).with_for_update())
            if inbound is not None and inbound.payload.get("history_cleared"):
                # The same /clear callback was already processed; confirm idempotently.
                return confirmation

        scope = (Message.bot_id == bot_id, Message.chat_id == chat_id)
        command_id = await session.scalar(select(Message.id).where(
            *scope, Message.message_id == request.message_id, Message.direction == "incoming",
        ))
        if command_id is not None:
            # The command is the cutoff for incoming messages. A previous reply can
            # have been saved after the command was accepted and before it was run.
            cutoff = or_(Message.id <= command_id, Message.direction == "outgoing")
        elif inbound is not None:
            # In a chat with history disabled only the callback receipt is stored.
            cutoff = Message.created_at <= inbound.created_at
        elif job_id and not test_chat:
            # Retention can remove the callback before a delayed job runs.
            queued_at = await session.scalar(select(Job.created_at).where(
                Job.id == job_id, Job.bot_id == bot_id, Job.chat_id == chat_id,
                Job.payload["message_id"].as_string() == request.message_id,
                Job.payload["command"].as_string() == "/clear",
            ))
            if queued_at is None:
                return "История чата не найдена."
            cutoff = Message.created_at <= queued_at
        else:
            # The test chat command itself is removed on the first execution.
            return "История чата не найдена."

        await session.execute(delete(Message).where(*scope, cutoff))
        conversation = await session.get(
            AgentConversation, conversation_key(bot_id, chat_id), with_for_update=True,
        )
        if conversation is not None:
            await reset_conversation(session, conversation)
        if inbound is not None:
            inbound.payload = {**inbound.payload, "history_cleared": True}
        if job_id:
            if reset is None:
                session.add(ChatHistoryReset(bot_id=bot_id, chat_id=chat_id, job_id=job_id))
            else:
                reset.job_id = job_id
    return confirmation


async def has_system_link(session, token: NotificationToken, internal_bot_id: uuid.UUID) -> bool:
    if token.bot_id is not None:
        return False
    return (await session.scalar(select(BotSystemAccess.id).where(
        BotSystemAccess.internal_bot_id == internal_bot_id,
        BotSystemAccess.system_id == token.integration_id,
        BotSystemAccess.enabled,
    ))) is not None


async def resolve_internal_target(session, token: NotificationToken | None, slug: str) -> InternalBot:
    if token and token.bot_id is not None:
        raise HTTPException(403, "Use a system-wide API key with bot_slug")
    internal = await session.scalar(
        select(InternalBot).options(raiseload(InternalBot.accesses)).where(InternalBot.slug == slug),
    )
    if internal is None:
        raise HTTPException(404, "Internal bot not found")
    if token and not await has_system_link(session, token, internal.id):
        raise HTTPException(403, "External system is not linked to the internal bot")
    return internal


async def require_botx(session, bot_id: uuid.UUID | None) -> Bot:
    if bot_id is None:
        raise HTTPException(409, "Internal bot has no BotX connection")
    bot = await session.get(Bot, bot_id)
    if bot is None or not bot.enabled or not bot.cts_url or not bot.secret_key:
        raise HTTPException(409, "BotX connection is disabled or incomplete")
    return bot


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
        internal = None
        bot_id = req.bot_id
        if req.bot_slug is not None:
            internal = await resolve_internal_target(session, token, req.bot_slug)
            bot_id = (await require_botx(session, internal.botx_id)).id
        elif req.botx_slug is not None:
            bot_id = await session.scalar(select(Bot.id).where(Bot.slug == req.botx_slug))
            if bot_id is None:
                raise HTTPException(404, "BotX connection not found")
        if req.run_id is not None:
            if token is None:
                raise HTTPException(401, "Integration token required")
            run = await authorize_run(session, token, req.run_id)
            if bot_id is not None and bot_id != run.bot_id:
                raise HTTPException(403, "bot_id does not match the assignment's bot")
            bot_id = run.bot_id
            # Уведомление по поручению уходит его автору в личный чат с ботом.
            try:
                recipient_huid = uuid.UUID(run.sender_id)
            except ValueError as exc:
                raise HTTPException(409, "Assignment has no valid author HUID") from exc
        user_targeted = req.email is not None or recipient_huid is not None
        if bot_id is None and token is not None:
            bot_id = token.bot_id
        if bot_id is None:
            raise HTTPException(
                422, "Specify bot_slug or botx_slug"
            )
        if token and internal is None and not await allows_notification(
            session, token, bot_id, req.chat_id, user_targeted=user_targeted,
        ):
            raise HTTPException(403, "System is not authorized to send to this BotX and chat")
        record = await session.get(Bot, bot_id)
        if record is None:
            raise HTTPException(404, "BotX connection not found")
        if not record.enabled or not record.cts_url or not record.secret_key:
            raise HTTPException(409 if req.botx_slug else 404, "BotX connection is disabled or incomplete")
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
        if internal:
            payload["internal_bot_id"] = str(internal.id)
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
