"""Durable A2A pauses and admission of explicitly threaded BotX decisions."""
from __future__ import annotations

from datetime import UTC
from uuid import UUID

from sqlalchemy import func, select, update

from .a2a import A2A_TERMINAL_STATUSES, A2AConfirmation
from .agent_common import MAX_MESSAGE_CHARS, _now, _uuid
from .assignment_admission import _answer
from .integrations import HandlerRequest
from .models import Agent, AgentAction, AgentConfirmation, AgentConversation, AgentTask, InternalBot

CONFIRMATION_ERRORS = {
    "confirmation_unsupported_for_target": "Portal поддерживает подтверждения только для поручений планера.",
    "confirmation_not_allowed": "Поручение завершено: операция требует подтверждения, а для этого запуска оно недоступно.",
    "confirmation_declined": "Поручение завершено: операция отклонена.",
    "confirmation_expired": "Поручение завершено: срок подтверждения операции истёк.",
}


async def close_pauses(session, task_id: str, except_pause_id: UUID | None = None) -> None:
    query = update(AgentConfirmation).where(
        AgentConfirmation.task_id == task_id, AgentConfirmation.closed_at.is_(None),
    )
    if except_pause_id is not None:
        query = query.where(AgentConfirmation.pause_id != except_pause_id)
    await session.execute(query.values(closed_at=_now()))


async def clear_finished_bearer(session, task: AgentTask) -> None:
    if task.allow_confirmation and task.status in A2A_TERMINAL_STATUSES:
        pending = await session.scalar(select(AgentConfirmation.pause_id).where(
            AgentConfirmation.task_id == task.task_id, AgentConfirmation.decision_event_id.is_not(None),
            AgentConfirmation.decision_finished_at.is_(None),
        ).limit(1))
        if pending is None:
            task.confirmation_bearer = None


async def queue_confirmation(session, task: AgentTask, action: AgentAction, pause: A2AConfirmation) -> None:
    """Called with the task locked so polls and terminal callbacks serialize."""
    existing = await session.get(AgentConfirmation, (task.task_id, pause.pause_id))
    if existing is not None or not task.allow_confirmation or task.external_system_id is None:
        return
    if pause.expires_at <= _now():
        return
    session.add(AgentConfirmation(
        task_id=task.task_id, pause_id=pause.pause_id, external_system_id=task.external_system_id,
        bot_id=task.bot_id, chat_id=task.chat_id, initiator_huid=task.initiator_huid, expires_at=pause.expires_at,
    ))
    instruction = "\n\nОтветьте «да» или «нет» на это сообщение."
    question = pause.question
    if len(question) + len(instruction) > MAX_MESSAGE_CHARS:
        question = question[:MAX_MESSAGE_CHARS - len(instruction) - 1] + "…"
    session.add(AgentAction(
        pass_id=action.pass_id, conversation_id=task.conversation_id, kind="confirm_question",
        dedup_key=f"confirm-question:{task.task_id}:{pause.pause_id}", task_id=task.task_id,
        bot_id=task.bot_id, chat_id=task.chat_id,
        payload={"pause_id": str(pause.pause_id), "text": question + instruction},
    ))


async def admit_confirmation_reply(session_factory, request: HandlerRequest) -> str | None:
    """Return None for unrelated replies, an empty string for a consumed decision."""
    if request.metadata.get("test_chat") or not request.metadata.get("is_reply_to_bot"):
        return None
    reply = request.metadata.get("reply") or {}
    question_id = _uuid(reply.get("message_id"))
    bot_id, chat_id = _uuid(request.bot_id), _uuid(request.chat_id)
    if question_id is None or _uuid(reply.get("author_id")) != bot_id or bot_id is None or chat_id is None:
        return None
    async with session_factory.begin() as session:
        question = await session.scalar(select(AgentConfirmation).where(
            AgentConfirmation.bot_id == bot_id, AgentConfirmation.chat_id == chat_id,
            AgentConfirmation.question_message_id == question_id,
        ))
        if question is None:
            return None
        if _uuid(question.initiator_huid) != _uuid(request.user_id):
            return "Подтвердить операцию может только автор поручения."
        event_id = _uuid(request.message_id)
        if event_id is not None and question.decision_event_id == event_id:
            return ""
        task = await session.scalar(select(AgentTask).where(
            AgentTask.task_id == question.task_id,
        ).with_for_update())
        integration_id = await session.scalar(select(
            func.coalesce(Agent.external_system_id, InternalBot.external_system_id),
        ).select_from(InternalBot).join(Agent, Agent.internal_bot_id == InternalBot.id).join(
            AgentConversation, AgentConversation.agent_id == Agent.id,
        ).where(
            InternalBot.id == _uuid(request.internal_bot_id), InternalBot.botx_id == bot_id,
            AgentConversation.conversation_id == task.conversation_id,
        )) if task is not None else None
        if (
            task is None or task.status != "submitted" or task.pass_id is None
            or task.internal_bot_id != _uuid(request.internal_bot_id)
            or task.external_system_id != question.external_system_id or integration_id != question.external_system_id
            or question.closed_at is not None or question.expires_at.replace(tzinfo=UTC) <= _now()
        ):
            return "Это подтверждение уже закрыто."
        value = _answer(request.text, "boolean")
        if value is None or event_id is None:
            return "Ответьте «да» или «нет» на сообщение с вопросом."
        # A conditional write also protects a reply read just before another reply committed.
        recorded = await session.scalar(update(AgentConfirmation).where(
            AgentConfirmation.task_id == task.task_id, AgentConfirmation.pause_id == question.pause_id,
            AgentConfirmation.decision_event_id.is_(None), AgentConfirmation.closed_at.is_(None),
            AgentConfirmation.expires_at > _now(),
        ).values(decision_event_id=event_id, decision_value=value).returning(
            AgentConfirmation.pause_id,
        ).execution_options(synchronize_session=False))
        if recorded is None:
            return ""
        session.add(AgentAction(
            pass_id=task.pass_id, conversation_id=task.conversation_id, kind="confirm_response",
            dedup_key=f"confirm-response:{task.task_id}:{question.pause_id}", task_id=task.task_id,
            bot_id=bot_id, chat_id=chat_id, payload={"pause_id": str(question.pause_id)},
        ))
    return ""
