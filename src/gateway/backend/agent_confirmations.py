"""Durable A2A questions and admission of explicitly threaded BotX responses."""
from __future__ import annotations

from datetime import UTC
from typing import Literal
from uuid import UUID

from pybotx import BubbleMarkup, Button
from sqlalchemy import func, select, update

from .a2a import A2A_CONFIRM_COMMAND, A2A_INPUT_MAX_CHARS, A2A_TERMINAL_STATUSES, A2APause
from .agent_common import MAX_MESSAGE_CHARS, _now, _uuid
from .assignment_admission import _answer
from .integrations import HandlerRequest
from .models import (
    Agent,
    AgentA2ATarget,
    AgentAction,
    AgentConfirmation,
    AgentConversation,
    AgentTask,
    ExternalA2AAgent,
    InternalBot,
    UserGrant,
)

A2A_INTERACTION_ERRORS = {
    "confirmation_unsupported_for_target": "Portal поддерживает подтверждения только для поручений планера.",
    "confirmation_not_allowed": "Поручение завершено: операция требует подтверждения, а для этого запуска оно недоступно.",
    "confirmation_declined": "Поручение завершено: операция отклонена.",
    "confirmation_expired": "Поручение завершено: срок подтверждения операции истёк.",
    "input_unsupported_for_target": "Portal поддерживает уточнения только для поручений планера.",
    "input_required": "Поручение требует уточнения. Для этого запуска ответы на уточнения недоступны.",
    "input_expired": "Поручение завершено: срок ответа на уточнение истёк.",
}

CONFIRMATION_INSTRUCTION = "\n\nОтветьте «да» или «нет» на это сообщение."
INPUT_INSTRUCTION = "\n\nОтветьте текстом на это сообщение."


def closed_question_text(pause: AgentConfirmation) -> str:
    return "Уточнение закрыто." if pause.response_type == "text" else "Подтверждение закрыто."


def confirmation_bubbles(pause_id: str) -> BubbleMarkup:
    return BubbleMarkup([[
        Button(label="Подтвердить", command=A2A_CONFIRM_COMMAND, data={"pause_id": pause_id, "value": True}),
        Button(label="Отклонить", command=A2A_CONFIRM_COMMAND, data={"pause_id": pause_id, "value": False}),
    ]])


def _question_key(task_id: str, pause_id: UUID) -> str:
    return f"confirm-question:{task_id}:{pause_id}"


async def queue_question_update(session, pause: AgentConfirmation, status_text: str) -> None:
    """Queue an idempotent edit under the task lock once the question has a BotX ID."""
    if pause.question_message_id is None:
        return
    question = await session.scalar(select(AgentAction).where(
        AgentAction.dedup_key == _question_key(pause.task_id, pause.pause_id),
    ))
    if question is None or (pause.response_type == "boolean" and not question.payload.get("buttons")):
        return
    instruction = INPUT_INSTRUCTION if pause.response_type == "text" else CONFIRMATION_INSTRUCTION
    body = question.payload["text"].removesuffix(instruction)
    limit = MAX_MESSAGE_CHARS - len(status_text) - 2
    if len(body) > limit:
        body = body[:limit - 1] + "…"
    session.add(AgentAction(
        pass_id=question.pass_id, conversation_id=question.conversation_id, kind="confirm_update",
        dedup_key=f"confirm-update:{pause.task_id}:{pause.pause_id}", task_id=pause.task_id,
        bot_id=pause.bot_id, chat_id=pause.chat_id,
        payload={"message_id": str(pause.question_message_id), "text": f"{body}\n\n{status_text}"},
    ))


async def close_pause(session, pause: AgentConfirmation, status_text: str) -> None:
    if pause.closed_at is None:
        pause.closed_at = _now()
        await queue_question_update(session, pause, status_text)


async def close_pauses(
    session, task_id: str, except_pause_id: UUID | None = None, *, status_text: str | None = None,
) -> None:
    query = select(AgentConfirmation).where(
        AgentConfirmation.task_id == task_id, AgentConfirmation.closed_at.is_(None),
    )
    if except_pause_id is not None:
        query = query.where(AgentConfirmation.pause_id != except_pause_id)
    for pause in await session.scalars(query):
        text = status_text or closed_question_text(pause)
        if pause.expires_at.replace(tzinfo=UTC) <= _now():
            text = "Срок ответа на уточнение истёк." if pause.response_type == "text" else "Срок подтверждения истёк."
        await close_pause(session, pause, text)


async def clear_finished_bearer(session, task: AgentTask) -> None:
    if (task.allow_confirmation or task.allow_input) and task.status in A2A_TERMINAL_STATUSES:
        pending = await session.scalar(select(AgentConfirmation.pause_id).where(
            AgentConfirmation.task_id == task.task_id, AgentConfirmation.decision_event_id.is_not(None),
            AgentConfirmation.decision_finished_at.is_(None),
        ).limit(1))
        if pending is None:
            task.confirmation_bearer = None


async def queue_pause(
    session, task: AgentTask, action: AgentAction, pause: A2APause, response_type: Literal["text", "boolean"],
) -> None:
    """Called with the task locked so polls and terminal callbacks serialize."""
    existing = await session.get(AgentConfirmation, (task.task_id, pause.pause_id))
    if existing is not None or task.external_system_id is None:
        return
    if pause.expires_at <= _now():
        return
    session.add(AgentConfirmation(
        task_id=task.task_id, pause_id=pause.pause_id, external_system_id=task.external_system_id,
        bot_id=task.bot_id, chat_id=task.chat_id, initiator_huid=task.initiator_huid,
        expires_at=pause.expires_at, response_type=response_type,
    ))
    instruction = INPUT_INSTRUCTION if response_type == "text" else CONFIRMATION_INSTRUCTION
    question = pause.question
    if len(question) + len(instruction) > MAX_MESSAGE_CHARS:
        question = question[:MAX_MESSAGE_CHARS - len(instruction) - 1] + "…"
    session.add(AgentAction(
        pass_id=action.pass_id, conversation_id=task.conversation_id, kind="confirm_question",
        dedup_key=_question_key(task.task_id, pause.pause_id), task_id=task.task_id,
        bot_id=task.bot_id, chat_id=task.chat_id,
        payload={"pause_id": str(pause.pause_id), "response_type": response_type, "text": question + instruction},
    ))


async def admit_a2a_reply(session_factory, request: HandlerRequest) -> str | None:
    """Return None for unrelated replies, an empty string for a recorded response."""
    is_button = request.command == A2A_CONFIRM_COMMAND
    if request.metadata.get("test_chat") or not (is_button or request.metadata.get("is_reply_to_bot")):
        return None
    bot_id, chat_id = _uuid(request.bot_id), _uuid(request.chat_id)
    if is_button:
        question_id = _uuid(request.button_source_id)
        button_pause_id = _uuid(request.button_data.get("pause_id"))
        button_value = request.button_data.get("value")
        if question_id is None or button_pause_id is None or type(button_value) is not bool:
            return "Используйте кнопку на сообщении с вопросом."
    else:
        reply = request.metadata.get("reply") or {}
        question_id = _uuid(reply.get("message_id"))
        if _uuid(reply.get("author_id")) != bot_id:
            return None
    if question_id is None or bot_id is None or chat_id is None:
        return None
    async with session_factory.begin() as session:
        question = await session.scalar(select(AgentConfirmation).where(
            AgentConfirmation.bot_id == bot_id, AgentConfirmation.chat_id == chat_id,
            AgentConfirmation.question_message_id == question_id,
        ))
        if question is None or (is_button and (
            question.pause_id != button_pause_id or question.response_type != "boolean"
        )):
            return "Это подтверждение уже закрыто." if is_button else None
        is_text = question.response_type == "text"
        if _uuid(question.initiator_huid) != _uuid(request.user_id):
            if is_text:
                return "Ответить на уточнение может только автор поручения."
            return "Подтвердить операцию может только автор поручения."
        event_id = _uuid(request.message_id)
        if event_id is not None and question.decision_event_id == event_id:
            return ""
        task = await session.scalar(select(AgentTask).where(
            AgentTask.task_id == question.task_id,
        ).with_for_update())
        route = (await session.execute(select(
            Agent.id, func.coalesce(Agent.external_system_id, InternalBot.external_system_id),
        ).select_from(InternalBot).join(Agent, Agent.internal_bot_id == InternalBot.id).join(
            AgentConversation, AgentConversation.agent_id == Agent.id,
        ).where(
            InternalBot.id == _uuid(request.internal_bot_id), InternalBot.botx_id == bot_id,
            AgentConversation.conversation_id == task.conversation_id,
            AgentConversation.context_version == task.context_version,
        ))).first() if task is not None else None
        integration_id = None
        if route is not None:
            agent_id, integration_id = route
            if task.a2a_target is not None:
                integration_id = await session.scalar(select(ExternalA2AAgent.integration_id)
                    .join(AgentA2ATarget, AgentA2ATarget.target_id == ExternalA2AAgent.id)
                    .where(
                        AgentA2ATarget.agent_id == agent_id,
                        ExternalA2AAgent.id == task.a2a_target["id"],
                        ExternalA2AAgent.slug == task.a2a_target.get("slug"),
                        ExternalA2AAgent.endpoint.is_(None),
                    ))
        if (
            task is None or task.status != "submitted" or task.pass_id is None
            or task.internal_bot_id != _uuid(request.internal_bot_id)
            or task.external_system_id != question.external_system_id or integration_id != question.external_system_id
            or question.closed_at is not None or question.expires_at.replace(tzinfo=UTC) <= _now()
        ):
            return "Это уточнение уже закрыто." if is_text else "Это подтверждение уже закрыто."
        # A group command can reach templates that allow commands without a grant.
        # Treat it as an addressed reply when it targets an A2A text question.
        if is_text and request.command and request.chat_type == "group" and not await session.scalar(
            select(UserGrant.id).where(
                UserGrant.internal_bot_id == task.internal_bot_id,
                UserGrant.user_id == request.user_id,
                UserGrant.permission == "use",
            ).limit(1)
        ):
            return "У вас нет права отвечать боту в этом чате."
        value = button_value if is_button else _answer(request.text, question.response_type)
        if value is None or event_id is None:
            if is_text:
                return "Отправьте текст ответом на сообщение с вопросом."
            return "Ответьте «да» или «нет» на сообщение с вопросом."
        if isinstance(value, str) and len(value) > A2A_INPUT_MAX_CHARS:
            return f"Сократите ответ до {A2A_INPUT_MAX_CHARS} символов и отправьте его ещё раз."
        # A conditional write also protects a reply read just before another reply committed.
        recorded = await session.scalar(update(AgentConfirmation).where(
            AgentConfirmation.task_id == task.task_id, AgentConfirmation.pause_id == question.pause_id,
            AgentConfirmation.decision_event_id.is_(None), AgentConfirmation.closed_at.is_(None),
            AgentConfirmation.expires_at > _now(),
        ).values(
            decision_event_id=event_id, decision_value=value if isinstance(value, bool) else None,
            decision_text=value if isinstance(value, str) else None,
        ).returning(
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
