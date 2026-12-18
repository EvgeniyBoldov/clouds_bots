"""Queue, send and record notifications for ML Portal assignments."""
from __future__ import annotations

import asyncio
from uuid import UUID


from .models import AssignmentEvent, Bot, KopatychRun
from .portal import QUESTIONS, TERMINAL, AssignmentCallback, PortalEvent, _uuid
from .test_chat import save_reply


def _question_content(text: str, response_type: str | None) -> str:
    instruction = "Ответьте «да» или «нет» на это сообщение." if response_type == "boolean" else "Ответьте на это сообщение."
    return f"{text}\n{instruction}"


def _content(event: PortalEvent) -> str | None:
    if event.kind == "accepted":
        return "Копатыч принял поручение."
    if event.kind in QUESTIONS:
        text = event.payload.get("content")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Portal question has no text")
        response_type = event.payload.get("interaction", {}).get("response_schema", {}).get("type")
        return _question_content(text, response_type)
    if event.kind in TERMINAL:
        return event.payload.get("content") or {
            "completed": "Поручение выполнено.", "failed": "Не удалось выполнить поручение.",
            "cancelled": "Поручение отменено.",
        }[event.kind]
    if event.kind in {"waiting_timer", "running", "progress"}:
        return event.payload.get("content") or event.payload.get("text")
    raise ValueError(f"Unsupported portal event kind: {event.kind}")


def _event_key(payload: dict) -> tuple[UUID, UUID]:
    return UUID(payload["request_id"]), UUID(payload["event_id"])


def _assignment_job_payload(run: KopatychRun, event_id: UUID, kind: str, body: str) -> dict:
    return {
        "kind": "assignment_event", "request_id": str(run.request_id), "event_id": str(event_id),
        "external_system_id": run.external_system_id, "event_kind": kind,
        "delivery_text": body,
    }


def _callback_text(callback: AssignmentCallback) -> str:
    content = callback.result.get("text")
    if callback.kind == "question":
        return _question_content(content, callback.result["response_schema"]["type"])
    if content is None:
        return {"failed": "Не удалось выполнить поручение.", "cancelled": "Поручение отменено."}[callback.status]
    return content


async def deliver_assignment_event(session_factory, bot_client, payload: dict, *, before_send=None) -> UUID:
    request_id, event_id = _event_key(payload)
    async with session_factory() as session:
        run = await session.get(KopatychRun, request_id)
        event = await session.get(AssignmentEvent, (request_id, event_id))
        if run is None or event is None:
            raise ValueError("Assignment event lost its local request")
        if event.delivered_message_id:
            return event.delivered_message_id
        if run.bot_id is not None:
            bot = await session.get(Bot, run.bot_id)
            if not bot or not bot.enabled:
                raise ValueError("Assignment BotX is disabled or unavailable")
    callback = AssignmentCallback.model_validate(event.payload)
    if before_send is not None and run.bot_id is not None:
        await before_send()
    return await _reply_to_assignment(session_factory, bot_client, run, event_id, _callback_text(callback))


async def _reply_to_assignment(session_factory, bot_client, run: KopatychRun, event_id: UUID, body: str) -> UUID:
    if run.bot_id is None:
        async with session_factory.begin() as session:
            message_id = await save_reply(session, run.chat_id, body, delivery_key=f"assignment:{event_id}")
        if message_id is None:
            raise ValueError("Assignment test chat no longer exists")
        return message_id
    sent = await asyncio.wait_for(bot_client.reply_message(
        bot_id=run.bot_id, sync_id=run.source_message_id, body=body,
        metadata={"portal_event_id": str(event_id)},
    ), timeout=20)
    message_id = _uuid(sent)
    if message_id is None:
        raise RuntimeError("BotX did not return a reply message ID")
    return message_id


async def record_assignment_delivery(session, payload: dict, message_id: UUID) -> None:
    request_id, event_id = _event_key(payload)
    run = await session.get(KopatychRun, request_id, with_for_update=True)
    event = await session.get(AssignmentEvent, (request_id, event_id))
    if run is None or event is None:
        return
    callback = AssignmentCallback.model_validate(event.payload)
    event.delivered_message_id = message_id
    run.last_message_id = message_id
    if callback.kind == "question":
        run.pause_id = UUID(callback.result["pause_id"])
        run.question_message_id = message_id
        run.response_type = callback.result["response_schema"]["type"]
    else:
        run.pause_id = run.question_message_id = run.response_type = None
