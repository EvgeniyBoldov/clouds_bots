"""Turn queued BotX payloads into replies using the selected bot template."""
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from .. import db
from ..backend.config import settings
from ..backend.integrations import EchoHandler, ExternalSystem, HandlerRequest, HttpHandler
from ..backend.models import Bot, Chat, InternalBot, Message, NotificationIntegration
from ..bots.base import BaseBot, get_template, message_command

_config_cache: tuple[str, dict] | None = None


def _handler_configs() -> dict:
    """Parse ``handler_configs_json`` once per distinct configuration value."""
    global _config_cache
    raw = settings.handler_configs_json
    if _config_cache is None or _config_cache[0] != raw:
        _config_cache = (raw, json.loads(raw))
    return _config_cache[1]


def resolve_handler(name: str):
    configs = _handler_configs()
    config = configs.get(name, {})
    if config.get("type") == "http":
        return HttpHandler(config["url"], config.get("token", ""), config.get("timeout", 20))
    return EchoHandler()


async def legacy_summary(
    bot_id: uuid.UUID, chat_id: uuid.UUID, payload: dict, session=None
) -> str:
    """Compatibility path for /summary when the selected template does not override it."""
    if session is None:
        async with db.Session() as owned:
            return await legacy_summary(bot_id, chat_id, payload, session=owned)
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
            raise RuntimeError(result.error or "summary handler failed")
        if result.text:
            summaries.append(result.text)
    return "\n".join(summaries) or "Не удалось сформировать саммари."


async def _resolve_external_system(session, command_info, bot_record):
    """Resolve the external system a command/message is routed to."""
    if session is None:
        async with db.Session() as owned:
            return await _resolve_external_system(owned, command_info, bot_record)
    if command_info and command_info.external_system:
        system = await session.scalar(select(NotificationIntegration).where(
            NotificationIntegration.slug == command_info.external_system,
        ))
        return system_connection(system)
    if isinstance(bot_record, InternalBot) and bot_record.external_system_id is not None:
        system = await session.get(
            NotificationIntegration, bot_record.external_system_id
        )
        if system and system.outbound_url:
            return system_connection(system)
    return None


async def dispatch_template_message(
    bot_record: InternalBot | Bot, request: HandlerRequest, session=None
) -> str:
    registration = get_template(bot_record.template_id)
    if registration is None:
        return (
            f"Шаблон бота «{bot_record.template_id}» недоступен. "
            "Выберите доступный шаблон в админке."
        )

    template_class = registration.bot_class
    command_name = request.command.lower() if request.command else None
    command_info = template_class.command_info(template_class.command_name(request))
    if (
        template_class.legacy_summary
        and command_name == "/summary"
        and command_info is None
    ):
        if isinstance(bot_record, InternalBot) and not bot_record.groups_enabled:
            return "Хранение истории групп для этого бота выключено."
        payload = {
            "text": request.text,
            "sender_id": request.user_id,
            "message_id": request.message_id,
            "is_group": request.chat_type == "group",
        }
        if session is None:
            return await legacy_summary(
                uuid.UUID(request.bot_id), uuid.UUID(request.chat_id), payload
            )
        return await legacy_summary(
            uuid.UUID(request.bot_id), uuid.UUID(request.chat_id), payload,
            session=session,
        )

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
    if result.status != "completed" or result.error:
        raise RuntimeError(result.error or "bot template handler failed")
    return result.text or ""


async def dispatch_internal_bot_message(
    bot_record: InternalBot, request: HandlerRequest, session=None
) -> str:
    command_name = request.command or message_command(request.text)
    if command_name:
        backend = get_template(bot_record.template_id)
        if not backend or not (
            backend.bot_class.has_command(command_name)
            or (command_name == "/summary" and backend.bot_class.legacy_summary)
        ):
            return ""
        dispatched = replace(request, command=command_name)
        if session is None:
            return await dispatch_template_message(bot_record, dispatched)
        return await dispatch_template_message(bot_record, dispatched, session=session)
    if request.chat_type == "group" and not (
        request.metadata.get("is_mentioned") or request.metadata.get("is_reply_to_bot")
    ):
        return ""
    # Обычный текст обрабатывает шаблон бота: BaseBot.on_message направляет его
    # назначенному агенту, подклассы могут определить своё поведение.
    backend = get_template(bot_record.template_id)
    handler_class = backend.bot_class if backend else BaseBot
    result = await handler_class().dispatch(request)
    return result.text or ""


def system_connection(system: NotificationIntegration | None) -> ExternalSystem | None:
    if system is None or not system.outbound_url:
        return None
    return ExternalSystem(
        system.id,
        system.name,
        system.outbound_url,
        system.outbound_auth_type,
        system.outbound_token,
        system.slug,
        system.protocol,
        verify_tls=system.verify_tls,
        source=system.a2a_source,
    )


async def dispatch_queued_message(
    bot_record: InternalBot,
    bot_id: uuid.UUID,
    chat_id: uuid.UUID,
    payload: dict,
    session=None,
) -> str:
    command_name = payload.get("command") or (
        "/summary" if payload.get("kind") == "summary" else None
    )
    request = HandlerRequest(
        bot_id=str(bot_id),
        chat_id=str(chat_id),
        chat_type="group" if payload.get("is_group") else "personal",
        user_id=payload["sender_id"],
        message_id=payload["message_id"],
        text=payload["text"],
        command=command_name,
        metadata={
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
            "chat_settings": payload.get("chat_settings"),
        },
        internal_bot_id=str(bot_record.id),
    )
    if session is None:
        return await dispatch_internal_bot_message(bot_record, request)
    return await dispatch_internal_bot_message(bot_record, request, session=session)
