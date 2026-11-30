"""Local delivery for the admin chat transport."""

from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select

from .models import BotTestChat, Message


async def save_reply(session, chat_id: UUID, text: str, *, delivery_key: str) -> UUID | None:
    chat = await session.get(BotTestChat, chat_id, with_for_update=True)
    if chat is None:
        return None
    message_id = uuid5(NAMESPACE_URL, f"gateway-test-chat:{chat_id}:{delivery_key}")
    existing = await session.scalar(select(Message.id).where(
        Message.bot_id == chat.internal_bot_id, Message.message_id == str(message_id),
        Message.direction == "outgoing",
    ))
    if existing is None:
        session.add(Message(
            bot_id=chat.internal_bot_id, chat_id=chat_id, message_id=str(message_id),
            sender_id=str(chat.internal_bot_id), direction="outgoing", body=text,
        ))
    return message_id
