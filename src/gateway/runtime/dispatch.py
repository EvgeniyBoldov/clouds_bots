"""Turn queued BotX payloads into replies using the selected bot template."""
import json
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from .. import db
from ..backend import metrics
from ..backend.chats import template_chat_settings
from ..backend.config import settings
from ..backend.integrations import (
    EchoHandler,
    ExternalSystem,
    HandlerRequest,
    HandlerResult,
    HttpHandler,
)
from ..backend.models import (
    Bot,
    Chat,
    ChatHistoryReset,
    InternalBot,
    Message,
    NotificationIntegration,
)
from ..bots.base import BaseBot, get_template

logger = logging.getLogger(__name__)
_config_cache: tuple[str, dict] | None = None


def _handler_configs() -> dict:
    """Parse ``handler_configs_json`` once per distinct configuration value."""
    global _config_cache
    raw = settings.handler_configs_json
    if _config_cache is None or _config_cache[0] != raw:
        configs = json.loads(raw)
        if configs:
            logger.warning(
                "GATEWAY_HANDLER_CONFIGS_JSON is deprecated; configure new integrations "
                "through saved external systems and use A2A for agent task delegation"
            )
        _config_cache = (raw, configs)
    return _config_cache[1]


def resolve_handler(name: str):
    configs = _handler_configs()
    config = configs.get(name, {})
    if config.get("type") == "http":
        return HttpHandler(config["url"], config.get("token", ""), config.get("timeout", 20))
    return EchoHandler()


async def legacy_summary(
    bot_id: uuid.UUID, chat_id: uuid.UUID, payload: dict, *, session
) -> str:
    """Compatibility path for /summary when the selected template does not override it."""
    if not payload.get("is_group"):
        return "Команда /summary доступна только в группе."
    args = payload["text"].split()
    span = (
        timedelta(days=7)
        if len(args) > 1 and args[1].lower() == "7d"
        else timedelta(hours=24)
    )
    since = datetime.now(UTC) - span
    chat_record = await session.scalar(
        select(Chat).where(Chat.bot_id == bot_id, Chat.chat_id == chat_id)
    )
    if not chat_record:
        return "Хранение истории для этого чата выключено."
    messages = (
        await session.scalars(
            select(Message).where(
                Message.bot_id == bot_id,
                Message.chat_id == chat_id,
                Message.created_at >= since,
                Message.direction == "incoming",
            ).order_by(Message.created_at)
        )
    ).all()
    if not messages:
        return "За выбранный период история отсутствует."
    handler = resolve_handler(chat_record.handler_name or "summary")
    chunks, chunk = [], ""
    for row in messages:
        line = f"{row.sender_name or row.sender_id}: {row.body}\n"
        if len(chunk) + len(line) > 5000 and chunk:
            chunks.append(chunk)
            chunk = ""
        chunk += line
    if chunk:
        chunks.append(chunk)
    summaries = []
    for index, part in enumerate(chunks):
        result = await handler.handle(HandlerRequest(
            str(bot_id), str(chat_id), "group", payload["sender_id"],
            payload["message_id"], "Составь краткое содержание переписки.",
            command="/summary", context=[{"part": index + 1, "text": part}],
        ))
        if result.status != "completed" or result.error:
            raise RuntimeError(
                f"summary handler failed for chat {chat_id} part {index + 1}: "
                f"{result.error or 'no text'}"
            )
        if result.text:
            summaries.append(result.text)
    if not summaries:
        logger.warning("Summary handler returned no text for chat %s", chat_id)
    return "\n".join(summaries) or "Не удалось сформировать саммари."


async def _resolve_external_system(session, command_info, bot_record):
    """Resolve the external system a command/message is routed to.

    Returns ``None`` both when nothing is bound and when a binding exists but
    cannot be used. The second case is a configuration error, so it is logged.
    """
    if command_info and command_info.external_system:
        slug = command_info.external_system
        system = await session.scalar(select(NotificationIntegration).where(
            NotificationIntegration.slug == slug,
        ))
        if system is None:
            logger.warning(
                "Command %s references external system %r which does not exist",
                command_info.name, slug,
            )
            return None
        connection = system_connection(system)
        if connection is None:
            logger.warning(
                "External system %r is bound to command %s but has no outbound URL",
                slug, command_info.name,
            )
        return connection
    if isinstance(bot_record, InternalBot) and bot_record.external_system_id is not None:
        system = await session.get(
            NotificationIntegration, bot_record.external_system_id
        )
        if system is None:
            logger.warning(
                "Internal bot %s references external system id %s which does not exist",
                bot_record.id, bot_record.external_system_id,
            )
            return None
        if system.outbound_url:
            return system_connection(system)
        logger.warning(
            "External system %r (id=%s) is bound to internal bot %s but has no outbound URL",
            system.slug, system.id, bot_record.id,
        )
    return None


async def dispatch_template_message(
    bot_record: InternalBot | Bot, request: HandlerRequest, *, session
) -> str:
    reply = await _dispatch_template_reply(bot_record, request, session=session)
    return reply.text or ""


async def _dispatch_template_reply(
    bot_record: InternalBot | Bot, request: HandlerRequest, *, session
) -> HandlerResult:
    registration = get_template(bot_record.template_id)
    if registration is None:
        logger.error(
            "No template is registered for internal bot %s (template_id=%r)",
            getattr(bot_record, "id", None), bot_record.template_id,
        )
        metrics.ingress_dropped("unknown_template")
        return HandlerResult(text=(
            f"Шаблон бота «{bot_record.template_id}» недоступен. "
            "Выберите доступный шаблон в админке."
        ))

    template_class = registration.bot_class
    command_name = template_class.command_name(request)
    command_info = template_class.command_info(command_name)
    if (
        template_class.legacy_summary
        and command_name == "/summary"
        and command_info is None
    ):
        if isinstance(bot_record, InternalBot) and not bot_record.groups_enabled:
            return HandlerResult(text="Хранение истории групп для этого бота выключено.")
        payload = {
            "text": request.text,
            "sender_id": request.user_id,
            "message_id": request.message_id,
            "is_group": request.chat_type == "group",
        }
        return HandlerResult(text=await legacy_summary(
            uuid.UUID(request.bot_id), uuid.UUID(request.chat_id), payload,
            session=session,
        ))

    if (
        registration.id == "echo"
        and bot_record.default_handler not in ("", "echo")
        and (
            request.chat_type != "group"
            or request.metadata.get("is_mentioned")
            or request.metadata.get("is_reply_to_bot")
            or command_name
        )
        and command_info is None
    ):
        result = await resolve_handler(bot_record.default_handler).handle(request)
    else:
        connection = await _resolve_external_system(session, command_info, bot_record)
        if connection is not None:
            request = replace(request, external_system=connection)
        result = await template_class().dispatch(request)
    return _checked_reply(
        result,
        template_id=bot_record.template_id,
        command=command_name,
        chat_id=request.chat_id,
    )


def _checked_reply(
    result: HandlerResult, *, template_id: str, command: str | None, chat_id: str
) -> HandlerResult:
    if result.status != "completed" or result.error:
        raise RuntimeError(
            f"{template_id}/{command or '-'} failed for chat {chat_id}: "
            f"{result.error or result.status}"
        )
    return result


async def dispatch_internal_bot_message(
    bot_record: InternalBot, request: HandlerRequest, *, session
) -> str:
    reply = await _dispatch_internal_reply(bot_record, request, session=session)
    return reply.text or ""


async def _dispatch_internal_reply(
    bot_record: InternalBot, request: HandlerRequest, *, session
) -> HandlerResult:
    backend = get_template(bot_record.template_id)
    handler_class = backend.bot_class if backend else BaseBot
    handler = handler_class()
    command_name = handler_class.command_name(request)
    if command_name != "/clear":
        answer = await handler.answer_a2a_question(request)
        if answer is not None:
            return HandlerResult(text=answer)
    if command_name:
        if not backend or not (
            backend.bot_class.has_command(command_name)
            or (command_name == "/summary" and backend.bot_class.legacy_summary)
        ):
            return HandlerResult()
        dispatched = replace(request, command=command_name)
        return await _dispatch_template_reply(bot_record, dispatched, session=session)
    return _checked_reply(
        await handler.dispatch(request),
        template_id=bot_record.template_id,
        command=command_name,
        chat_id=request.chat_id,
    )


def system_connection(system: NotificationIntegration | None) -> ExternalSystem | None:
    if system is None:
        return None
    return ExternalSystem.from_record(system)


async def dispatch_queued_message(
    bot_record: InternalBot,
    bot_id: uuid.UUID,
    chat_id: uuid.UUID,
    payload: dict,
    session=None,
) -> str:
    """Dispatch a queued payload and return its text for text-only consumers."""
    if session is None:
        async with db.Session() as owned:
            return await dispatch_queued_message(bot_record, bot_id, chat_id, payload, session=owned)
    reply = await dispatch_queued_reply(bot_record, bot_id, chat_id, payload, session=session)
    return reply.text or ""


async def dispatch_queued_reply(
    bot_record: InternalBot, bot_id: uuid.UUID, chat_id: uuid.UUID, payload: dict, *, session,
) -> HandlerResult:
    """Dispatch a queued BotX message with its markup and the worker's session."""
    command_name = payload.get("command") or (
        "/summary" if payload.get("kind") == "summary" else None
    )
    job_id = payload.get("job_id")
    if job_id and command_name != "/clear":
        reset = await session.get(ChatHistoryReset, (bot_id, chat_id))
        if reset is not None and job_id < reset.job_id:
            return HandlerResult()
    request = HandlerRequest(
        bot_id=str(bot_id),
        chat_id=str(chat_id),
        chat_type="group" if payload.get("is_group") else "personal",
        user_id=payload["sender_id"],
        message_id=payload["message_id"],
        text=payload["text"],
        command=command_name,
        button_source_id=payload.get("button_source_id"),
        button_data=payload.get("button_data") or {},
        metadata={
            "job_id": job_id,
            "is_mentioned": payload.get("is_mentioned", False),
            "is_reply_to_bot": payload.get("is_reply_to_bot", False),
            "test_chat": payload.get("kind") == "test_message",
            "reply": payload.get("reply"),
            "sender_name": payload.get("sender_name"),
            "sender_timezone": payload.get("sender_timezone"),
            "sender_ad_login": payload.get("sender_ad_login"),
            "sender_ad_domain": payload.get("sender_ad_domain"),
            # Сохранённые данные чата: для созданных через API чатов —
            # полный запрос создания (create_request/create_members).
            "chat_settings": template_chat_settings(payload.get("chat_settings")),
        },
        internal_bot_id=str(bot_record.id),
    )
    return await _dispatch_internal_reply(bot_record, request, session=session)
