"""LLM-driven agents: dialog events, passes, task delegation (A2A) and delivery.

Implements CLOUDS_TZ.md on top of the contract in CONTRACT.md:

* Bot messages, timers and A2A results are recorded in a durable queue keyed by a
  unique source key; senders are acknowledged only after the row is committed.
* Every dialog processes its events sequentially in registration order. One pass
  handles one event, pins the prompt revision, and commits the decision, the
  schedule and the outgoing actions in a single transaction while holding a lock
  that is verified again at commit time.
* Actions are delivered independently under durable keys. BotX has no client
  idempotency key, so an unconfirmed send is recorded as ``uncertain`` instead of
  being retried. Task submission is idempotent by ``task_id``.
* Task state (``agent_tasks``) is stored separately from pass state (``agent_passes``).

The implementation is split by seam: :mod:`gateway.backend.a2a`,
:mod:`gateway.backend.agent_events`, :mod:`gateway.backend.agent_passes`,
:mod:`gateway.backend.agent_delivery`, :mod:`gateway.backend.agent_llm` and
:mod:`gateway.backend.run_credentials`. This module keeps the historical import
surface (``gateway.backend.agents``) working for routers, services and tests.
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from .. import db
from . import botx_client
from .a2a import (
    A2AClient,
    A2APendingTask,
    A2AResult,
    A2ATaskOutcome,
    AcceptedTask,
    TaskSubmissionRejected,
    a2a_tasks_url,
    task_payload,
)
from .agent_common import _uuid, logger
from .agent_delivery import (
    _task_client,
    agent_journal,
    deliver_next_action,
    retry_action,
)
from .agent_events import (
    accept_result,
    claim_head_event,
    conversation_key,
    ensure_conversation,
    finish_pass,
    process_next_event,
    record_message_event,
    release_stale_locks,
    retry_event,
)
from .agent_llm import (
    LLM_CONNECTORS,
    LLMRegistry,
    check_llm,
    describe_error,
    make_llm,
)
from .agent_passes import (
    PROTOCOL,
    AgentDecision,
    AgentTaskInput,
    build_messages,
    commit_decision,
    load_tasks,
    load_transcript,
    run_pass,
    sender_block,
    target_label,
)
from .agent_worker import run_agent_worker, stale_conversation_timers
from .identity import display_name
from .integrations import HandlerRequest
from .models import Agent, Bot
from .run_credentials import (
    chat_run_credential_entries,
    resolve_identity_mail,
    set_chat_run_credential,
)

__all__ = [
    "LLM_CONNECTORS",
    "PROTOCOL",
    "A2AClient",
    "A2APendingTask",
    "A2AResult",
    "A2ATaskOutcome",
    "AcceptedTask",
    "Agent",
    "AgentDecision",
    "AgentTaskInput",
    "Bot",
    "HandlerRequest",
    "LLMRegistry",
    "TaskSubmissionRejected",
    "_task_client",
    "_uuid",
    "a2a_tasks_url",
    "accept_result",
    "agent_journal",
    "build_messages",
    "chat_run_credential_entries",
    "check_llm",
    "claim_head_event",
    "commit_decision",
    "conversation_key",
    "deliver_next_action",
    "describe_error",
    "display_name",
    "ensure_conversation",
    "finish_pass",
    "handle_agent_text",
    "load_tasks",
    "load_transcript",
    "logger",
    "lookup_display_name",
    "make_llm",
    "process_next_event",
    "record_message_event",
    "release_stale_locks",
    "resolve_identity_mail",
    "retry_action",
    "retry_event",
    "run_agent_worker",
    "run_pass",
    "sender_block",
    "set_chat_run_credential",
    "stale_conversation_timers",
    "target_label",
    "task_payload",
]


async def handle_agent_text(request: HandlerRequest, *, text: str | None = None) -> str | None:
    """Обычный текст: записать событие диалога для агента, назначенного боту.

    Вызывается из ``BaseBot.on_message``, поэтому текст обрабатывает любой бот,
    наследующий базовый класс. Без назначенного агент отвечает, что бот
    принимает только команды.
    """
    if text is None:
        if request.command is not None or request.text.startswith("/"):
            return "Неизвестная команда. Напишите сообщение без слэша или используйте /help."
        if request.chat_type == "group" and not (
            request.metadata.get("is_mentioned") or request.metadata.get("is_reply_to_bot")
        ):
            return None
        text = request.text
    text = text.strip()
    if not text or request.internal_bot_id is None:
        return None
    async with db.Session() as session:
        agent = await session.scalar(select(Agent).where(Agent.internal_bot_id == UUID(request.internal_bot_id)))
    if agent is None:
        return "Я принимаю только команды. Обычные сообщения читать не умею."
    sender_name = request.metadata.get("sender_name")
    if not sender_name and not request.metadata.get("test_chat") and (huid := _uuid(request.user_id)):
        sender_name = await lookup_display_name(db.Session, UUID(request.bot_id), huid)
    await record_message_event(
        db.Session, agent_id=agent.id, internal_bot_id=UUID(request.internal_bot_id),
        bot_id=UUID(request.bot_id), chat_id=UUID(request.chat_id), chat_type=request.chat_type,
        user_id=request.user_id, message_id=request.message_id, text=text,
        sender_name=sender_name, sender_timezone=request.metadata.get("sender_timezone"),
        reply=request.metadata.get("reply"),
        identity={"ad_login": request.metadata.get("sender_ad_login"),
                  "ad_domain": request.metadata.get("sender_ad_domain")},
        test_chat=request.metadata.get("test_chat", False),
        job_id=request.metadata.get("job_id"),
    )
    return None


async def lookup_display_name(session_factory, bot_id: UUID, user_huid: UUID) -> str | None:
    """Best-effort name from CTS when the callback carried none; a short timeout keeps the queue moving."""
    async with session_factory() as session:
        bot = await session.get(Bot, bot_id)
    if bot is None or not bot.cts_url or not bot.secret_key:
        return None
    try:
        async with botx_client.BotXClient(bot_id=bot.id, cts_url=bot.cts_url, secret_key=bot.secret_key,
                              timeout=5.0) as client:
            record = await client.find_user_by_huid(user_huid)
    except botx_client.BotXClientError as exc:
        logger.warning(
            "Sender name lookup for %s in bot %s failed: %s", user_huid, bot_id, exc
        )
        return None
    except (KeyError, TypeError, ValueError):
        logger.warning(
            "Sender name lookup for %s in bot %s returned an unexpected payload",
            user_huid, bot_id,
            exc_info=True,
        )
        return None
    except Exception:  # noqa: BLE001 - a missing name must never block the event
        logger.exception(
            "Sender name lookup for %s in bot %s crashed", user_huid, bot_id
        )
        return None
    record = record or {}
    return display_name(record.get("name") or record.get("public_name"))
