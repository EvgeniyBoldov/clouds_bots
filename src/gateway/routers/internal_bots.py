"""Admin API for internal bots and their test chats."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select

from .. import db
from ..backend import agents
from ..backend.models import (
    Agent,
    AgentAction,
    AgentEvent,
    BotTestChat,
    InternalBot,
    Job,
    Message,
)
from ..bots.base import message_command
from ..schemas import BotTestMessageRequest, InternalBotAccessRequest, InternalBotRequest
from ..security import authorized
from ..services.bots import set_bot_slug
from ..services.internal_bots import (
    internal_bot_info,
    require_test_chat,
    update_internal_bot_accesses,
    update_internal_bot_agent,
    update_internal_bot_system,
    update_internal_settings,
    validate_internal_bot_connection,
)

router = APIRouter()

_INTERNAL_BOTS_URL = "/api/v1/admin/internal-bots"
_BOT_TEST_CHATS_URL = _INTERNAL_BOTS_URL + "/{internal_bot_id}/test-chats"


@router.get(_INTERNAL_BOTS_URL, dependencies=[Depends(authorized)])
async def list_internal_bots():
    async with db.Session() as session:
        rows = await session.execute(
            select(InternalBot, Agent)
            .outerjoin(Agent, Agent.internal_bot_id == InternalBot.id)
            .order_by(InternalBot.name, InternalBot.id)
        )
        return [internal_bot_info(record, agent) for record, agent in rows]


@router.post(_INTERNAL_BOTS_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_internal_bot(req: InternalBotRequest):
    async with db.Session.begin() as session:
        await validate_internal_bot_connection(session, req.botx_id)
        record = InternalBot(botx_id=req.botx_id, accesses=[])
        update_internal_settings(record, req)
        await update_internal_bot_system(session, record, req)
        await set_bot_slug(session, record, req.slug)
        session.add(record)
        await session.flush()
        await update_internal_bot_agent(session, record, req)
        await session.flush()
        return internal_bot_info(
            record, await session.get(Agent, req.agent_id) if req.agent_id else None
        )


@router.put(_INTERNAL_BOTS_URL + "/{internal_bot_id}", dependencies=[Depends(authorized)])
async def update_internal_bot(internal_bot_id: uuid.UUID, req: InternalBotRequest):
    async with db.Session.begin() as session:
        change_connection = "botx_id" in req.model_fields_set
        if change_connection:
            await validate_internal_bot_connection(session, req.botx_id, internal_bot_id)
        record = await session.get(InternalBot, internal_bot_id, with_for_update=True)
        if not record:
            raise HTTPException(404, "Internal bot not found")
        await set_bot_slug(session, record, req.slug)
        update_internal_settings(record, req)
        await update_internal_bot_system(session, record, req)
        if change_connection:
            record.botx_id = req.botx_id
        await update_internal_bot_agent(session, record, req)
        await session.flush()
        agent = await session.scalar(select(Agent).where(Agent.internal_bot_id == record.id))
        return internal_bot_info(record, agent)


@router.patch(
    _INTERNAL_BOTS_URL + "/{internal_bot_id}/accesses",
    dependencies=[Depends(authorized)],
    status_code=204,
)
async def patch_internal_bot_accesses(internal_bot_id: uuid.UUID, req: InternalBotAccessRequest):
    async with db.Session.begin() as session:
        record = await session.get(InternalBot, internal_bot_id, with_for_update=True)
        if record is None:
            raise HTTPException(404, "Внутренний бот не найден.")
        await update_internal_bot_accesses(session, record, req)
    return Response(status_code=204)


@router.delete(
    _INTERNAL_BOTS_URL + "/{internal_bot_id}",
    dependencies=[Depends(authorized)],
    status_code=204,
)
async def delete_internal_bot(internal_bot_id: uuid.UUID):
    async with db.Session.begin() as session:
        record = await session.get(InternalBot, internal_bot_id, with_for_update=True)
        if record is None:
            raise HTTPException(404, "Internal bot not found")
        await session.delete(record)
    return Response(status_code=204)


@router.post(_BOT_TEST_CHATS_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_bot_test_chat(internal_bot_id: uuid.UUID):
    async with db.Session.begin() as session:
        if await session.get(InternalBot, internal_bot_id) is None:
            raise HTTPException(404, "Внутренний бот не найден.")
        chat = BotTestChat(internal_bot_id=internal_bot_id)
        session.add(chat)
        await session.flush()
        return {"chat_id": chat.id}


@router.get(_BOT_TEST_CHATS_URL + "/{chat_id}", dependencies=[Depends(authorized)])
async def read_bot_test_chat(internal_bot_id: uuid.UUID, chat_id: uuid.UUID):
    async with db.Session() as session:
        await require_test_chat(session, internal_bot_id, chat_id)
        messages = (await session.scalars(select(Message).where(
            Message.bot_id == internal_bot_id,
            Message.chat_id == chat_id,
        ).order_by(Message.id.desc()).limit(200))).all()
        queued = await session.scalar(select(Job.id).where(
            Job.chat_id == chat_id,
            Job.bot_id == internal_bot_id,
            Job.payload["kind"].as_string() == "test_message",
            Job.status.in_(("pending", "processing")),
        ).limit(1))
        conversation_id = agents.conversation_key(internal_bot_id, chat_id)
        event = await session.scalar(select(AgentEvent).where(
            AgentEvent.conversation_id == conversation_id,
            AgentEvent.kind != "timer",
        ).order_by(AgentEvent.id.desc()).limit(1))
        delivery = await session.scalar(select(AgentAction.id).where(
            AgentAction.conversation_id == conversation_id,
            AgentAction.kind == "send_message",
            AgentAction.status.in_(("pending", "processing")),
        ).limit(1))
        return {
            "messages": [
                {
                    "id": item.message_id,
                    "direction": item.direction,
                    "text": item.body,
                    "sender_name": item.sender_name,
                    "created_at": item.created_at,
                }
                for item in reversed(messages)
            ],
            "pending": bool(
                queued or delivery or (event and event.status in ("pending", "processing"))
            ),
            "error": event.error if event and event.status == "failed" else None,
            "agent_event_id": event.id if event else None,
        }


@router.post(
    _BOT_TEST_CHATS_URL + "/{chat_id}/messages",
    dependencies=[Depends(authorized)],
    status_code=202,
)
async def send_bot_test_message(
    internal_bot_id: uuid.UUID, chat_id: uuid.UUID, req: BotTestMessageRequest
):
    body = req.text
    if not body.strip() or "\x00" in body:
        raise HTTPException(422, "Введите сообщение.")
    async with db.Session.begin() as session:
        await require_test_chat(session, internal_bot_id, chat_id)
        reply = None
        if req.reply_to:
            target = await session.scalar(select(Message).where(
                Message.bot_id == internal_bot_id,
                Message.chat_id == chat_id,
                Message.message_id == str(req.reply_to),
                Message.direction == "outgoing",
            ))
            if target is None:
                raise HTTPException(404, "Сообщение для ответа не найдено.")
            reply = {
                "message_id": target.message_id,
                "body": target.body,
                "author_id": target.sender_id,
            }
        message_id = str(uuid.uuid4())
        sender_id = str(chat_id)
        session.add(Message(
            bot_id=internal_bot_id,
            chat_id=chat_id,
            message_id=message_id,
            sender_id=sender_id,
            direction="incoming",
            body=body,
        ))
        session.add(Job(bot_id=internal_bot_id, chat_id=chat_id, payload={
            "kind": "test_message",
            "text": body,
            "sender_id": sender_id,
            "message_id": message_id,
            "command": message_command(body),
            "reply": reply,
            "is_reply_to_bot": reply is not None,
        }))
    return {"message_id": message_id}
