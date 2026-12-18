"""Internal bot domain rules: settings, connection binding and test chats.

Helpers receive a caller-owned session and never commit; the admin router wraps
them in its unit of work.
"""
import uuid

from fastapi import HTTPException
from sqlalchemy import select

from ..backend import agents
from ..backend.models import (
    Agent,
    Bot,
    BotTestChat,
    BotSystemAccess,
    InternalBot,
    NotificationIntegration,
)
from ..bots.base import command_backend_id, get_template
from ..schemas import InternalBotAccessRequest, InternalBotRequest
from .integrations import validate_outbound_credentials


def internal_bot_info(record: InternalBot, agent: Agent | None = None) -> dict:
    return {
        "id": record.id,
        "name": record.name,
        "template_id": command_backend_id(record.template_id),
        "botx_id": record.botx_id,
        "groups_enabled": record.groups_enabled,
        "a2a_confirmation_enabled": bool(record.a2a_confirmation_enabled),
        "a2a_input_enabled": bool(record.a2a_input_enabled),
        "accesses": [
            dict(system_id=item.system_id, auth_type=item.auth_type, enabled=item.enabled,
                 auth_header_name=item.auth_header_name, source=item.source, token_set=bool(item.token))
            for item in record.accesses
        ],
        "group_history_enabled": record.groups_enabled,
        "external_system_id": record.external_system_id,
        "agent_id": agent.id if agent else None,
        "agent_name": agent.name if agent else None,
    }


def update_internal_settings(record: InternalBot, req: InternalBotRequest) -> None:
    name = req.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(422, "Bot name is invalid")
    if get_template(req.template_id) is None and req.template_id != record.template_id:
        raise HTTPException(422, "Unknown bot template")
    record.name = name
    record.template_id = command_backend_id(req.template_id)
    record.groups_enabled = req.groups_enabled
    record.group_history_enabled = req.groups_enabled


async def validate_internal_bot_connection(
    session, botx_id: uuid.UUID | None, internal_bot_id=None
):
    if botx_id is None:
        return
    if not await session.get(Bot, botx_id, with_for_update=True):
        raise HTTPException(404, "BotX connection not found")
    linked = await session.scalar(select(InternalBot.id).where(InternalBot.botx_id == botx_id))
    if linked is not None and linked != internal_bot_id:
        raise HTTPException(409, "BotX already has an incoming handler")


async def update_internal_bot_system(
    session, record: InternalBot, req: InternalBotRequest
):
    for field in ("a2a_confirmation_enabled", "a2a_input_enabled"):
        if field in req.model_fields_set:
            setattr(record, field, getattr(req, field))
    await update_internal_bot_accesses(session, record, req)


async def update_internal_bot_accesses(
    session, record: InternalBot, req: InternalBotAccessRequest
):
    current = {item.system_id: item for item in record.accesses}
    seen = set()
    for data in req.accesses or []:
        if data.system_id in seen:
            raise HTTPException(422, "Повторяющийся доступ к системе.")
        seen.add(data.system_id)
        system = await session.get(NotificationIntegration, data.system_id)
        if not system or not system.outbound_url:
            raise HTTPException(422, "Укажите систему с адресом API.")
        item = current.get(data.system_id)
        if not item:
            item = BotSystemAccess(system_id=data.system_id)
            record.accesses.append(item)
        if data.token is not None or item.auth_type != data.auth_type:
            item.token = validate_outbound_credentials(data.auth_type, data.token)
        item.auth_type = data.auth_type
        if data.auth_type != "api_key" or "auth_header_name" in data.model_fields_set:
            item.auth_header_name = data.auth_header_name
        item.source = data.source
        item.enabled = data.enabled
    if "external_system_id" not in req.model_fields_set:
        return
    if req.external_system_id is not None and not await session.get(
        NotificationIntegration, req.external_system_id
    ):
        raise HTTPException(404, "Внешняя система не найдена.")
    record.external_system_id = req.external_system_id


async def update_internal_bot_agent(session, record: InternalBot, req: InternalBotRequest):
    """Attach, swap or detach the bot's agent; a swapped-out agent becomes unbound."""
    if "agent_id" not in req.model_fields_set:
        return
    current = await session.scalar(select(Agent).where(Agent.internal_bot_id == record.id).with_for_update())
    if req.agent_id is not None and current is not None and current.id == req.agent_id:
        return
    agent = None
    if req.agent_id is not None:
        agent = await session.get(Agent, req.agent_id, with_for_update=True)
        if agent is None:
            raise HTTPException(404, "Агент не найден.")
        if agent.internal_bot_id is not None:
            raise HTTPException(409, f"Агент «{agent.name}» уже привязан к другому боту.")
    if current is not None:
        current.internal_bot_id = None
        await agents.stale_conversation_timers(session, current.id, None)
        await session.flush()
    if agent is not None:
        agent.internal_bot_id = record.id


async def require_test_chat(
    session, internal_bot_id: uuid.UUID, chat_id: uuid.UUID
) -> BotTestChat:
    chat = await session.get(BotTestChat, chat_id)
    if chat is None or chat.internal_bot_id != internal_bot_id:
        raise HTTPException(404, "Тестовый чат не найден.")
    return chat
