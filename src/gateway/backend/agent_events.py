"""Durable dialog events: registration, claiming, pass orchestration and retries."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError

from .a2a import A2ATaskOutcome
from .agent_common import _now, _uuid, logger
from .agent_confirmations import (
    A2A_INTERACTION_ERRORS,
    clear_finished_bearer,
    close_pauses,
)
from .agent_llm import LLMRegistry, describe_error
from .agent_locks import _locked_event, dialog_binding_matches, renew_event_lock, reset_conversation
from .agent_passes import AgentDecision, commit_decision, run_pass
from .chats import lock_chat
from .config import settings
from .identity import display_name, safe_timezone
from .llm_client import LLMErrorCode, LLMOutputError, LLMProviderError
from .models import (
    BotSystemAccess,
    Agent,
    AgentA2ATarget,
    AgentAction,
    AgentConversation,
    AgentEvent,
    AgentMessage,
    AgentPass,
    AgentResult,
    AgentTask,
    ChatHistoryReset,
    ExternalA2AAgent,
    InternalBot,
    NotificationIntegration,
    Message,
)
from .work_requests import find_chat_work


def conversation_key(bot_id: UUID, chat_id: UUID) -> str:
    """External dialog id from the contract: one bot's chat within the connector."""
    return f"{bot_id}:{chat_id}"


async def ensure_conversation(session, *, agent_id: int, internal_bot_id: UUID, bot_id: UUID,
                              chat_id: UUID, chat_type: str, test_chat: bool = False) -> AgentConversation:
    key = conversation_key(bot_id, chat_id)
    conversation = await session.get(AgentConversation, key, with_for_update=True)
    if conversation is None:
        conversation = AgentConversation(
            conversation_id=key, agent_id=agent_id, internal_bot_id=internal_bot_id,
            bot_id=None if test_chat else bot_id, chat_id=chat_id, chat_type=chat_type,
        )
        session.add(conversation)
        await session.flush()
    elif (conversation.agent_id, conversation.internal_bot_id) != (agent_id, internal_bot_id):
        await reset_conversation(session, conversation)
        conversation.agent_id, conversation.internal_bot_id = agent_id, internal_bot_id
        conversation.chat_type = chat_type
    return conversation


async def record_message_event(session_factory, *, agent_id: int, internal_bot_id: UUID, bot_id: UUID,
                               chat_id: UUID, chat_type: str, user_id: str, message_id: str, text: str,
                               reply: dict | None = None, identity: dict | None = None,
                               sender_name: str | None = None, sender_timezone: str | None = None,
                               test_chat: bool = False, job_id: int | None = None) -> bool:
    """Register a user message unless it was already registered or cleared."""
    source_id = _uuid(message_id)
    if source_id is None:
        return False
    source_key = f"message:{bot_id}:{source_id}"
    sender_name = display_name(sender_name)
    referenced = None
    if isinstance(reply, dict) and isinstance(reply.get("body"), str) and reply["body"].strip():
        referenced = {"text": reply["body"][:1000], "message_id": str(reply.get("message_id") or "")}
    payload = {
        "text": text, "sender_id": user_id, "sender_name": sender_name, "message_id": str(source_id),
        "chat_type": chat_type, "sender_timezone": safe_timezone(sender_timezone),
        "referenced_context": referenced, "identity": identity or {},
    }
    for attempt in (1, 2):
        try:
            async with session_factory.begin() as session:
                # Serialize admission with /clear, including the first message in a dialog.
                await lock_chat(session, bot_id, chat_id)
                reset = await session.get(ChatHistoryReset, (bot_id, chat_id))
                if reset is not None and job_id and job_id <= reset.job_id:
                    return False
                agent = await session.get(Agent, agent_id, with_for_update=True)
                if agent is None or agent.internal_bot_id != internal_bot_id:
                    return False
                if not test_chat and await session.scalar(select(InternalBot.botx_id).where(
                    InternalBot.id == internal_bot_id,
                )) != bot_id:
                    return False
                if await session.scalar(select(AgentEvent.id).where(AgentEvent.source_key == source_key)):
                    return False
                conversation = await ensure_conversation(
                    session, agent_id=agent_id, internal_bot_id=internal_bot_id, bot_id=bot_id,
                    chat_id=chat_id, chat_type=chat_type, test_chat=test_chat,
                )
                if reset is not None and referenced:
                    # BotX can include a quote of a message still visible in eXpress.
                    # After a reset, use a quote only if its source is in local history.
                    quoted_id = referenced["message_id"]
                    saved_body = await session.scalar(select(Message.body).where(
                        Message.bot_id == bot_id, Message.chat_id == chat_id,
                        Message.message_id == quoted_id,
                    ).limit(1))
                    if saved_body is None and (source := _uuid(quoted_id)) is not None:
                        saved_body = await session.scalar(select(AgentMessage.body).where(
                            AgentMessage.conversation_id == conversation.conversation_id,
                            AgentMessage.message_id == source,
                        ).limit(1))
                    payload["referenced_context"] = (
                        {"text": saved_body[:1000], "message_id": quoted_id}
                        if saved_body is not None else None
                    )
                same_user = conversation.initiator_huid == user_id
                # A later callback of the same speaker without a name keeps the known one.
                sender_name = sender_name or (conversation.initiator_name if same_user else None)
                payload["sender_name"] = sender_name
                payload["sender_timezone"] = safe_timezone(
                    sender_timezone, conversation.timezone if same_user else None,
                )
                conversation.reply_to_message_id = source_id
                conversation.initiator_huid = user_id
                conversation.initiator_name = sender_name
                conversation.timezone = payload["sender_timezone"]
                event = AgentEvent(
                    conversation_id=conversation.conversation_id, source_key=source_key, kind="message",
                    payload=payload, not_before=_now(), context_version=conversation.context_version,
                )
                session.add(event)
                await session.flush()
                session.add(AgentMessage(
                    conversation_id=conversation.conversation_id, message_id=source_id, sender_id=user_id,
                    sender_name=sender_name, direction="incoming", body=text, event_id=event.id,
                ))
            return True
        except IntegrityError:
            # A concurrent writer registered the same message first; the retry observes it.
            if attempt == 2:
                raise
    return False


def task_origin(task: AgentTask) -> dict:
    return {
        "initiator_huid": task.initiator_huid, "initiator_name": task.initiator_name,
        "timezone": task.initiator_timezone, "identity": task.initiator_identity,
        "reply_to_message_id": str(task.reply_to_message_id) if task.reply_to_message_id else None,
    }


async def accept_result(
    session, integration_id: int, body: A2ATaskOutcome, *, bot_scope: UUID | None = None,
) -> None:
    """Store the single terminal outcome of a task and wake the agent; raises 404/409 per contract."""
    task = await session.scalar(
        select(AgentTask).where(AgentTask.task_id == body.task_id).with_for_update()
    )
    if task is None or task.external_system_id != integration_id or (bot_scope is not None and task.bot_id != bot_scope):
        raise HTTPException(404, detail={"code": "task_not_found"})
    if body.conversation_id != task.conversation_id:
        raise HTTPException(409, detail={"code": "conversation_mismatch"})
    raw = body.model_dump(mode="json")
    previous = await session.scalar(select(AgentResult).where(AgentResult.task_id == body.task_id))
    if previous is not None:
        if previous.event_id != body.event_id:
            raise HTTPException(409, detail={"code": "task_closed"})
        if previous.raw != raw:
            raise HTTPException(409, detail={"code": "event_conflict"})
        return
    outcome = body.outcome()
    task.status, task.result, task.finished_at = body.status, outcome, _now()
    if task.allow_confirmation or task.allow_input:
        code = (body.error or {}).get("code")
        message = A2A_INTERACTION_ERRORS.get(code) if isinstance(code, str) else None
        await close_pauses(session, task.task_id, status_text=message)
        await clear_finished_bearer(session, task)
    session.add(AgentResult(
        task_id=task.task_id, event_id=body.event_id, conversation_id=body.conversation_id,
        status=body.status, payload=outcome, raw=raw, integration_id=integration_id,
    ))
    session.add(AgentEvent(
        conversation_id=task.conversation_id, source_key=f"result:{task.task_id}:{body.event_id}",
        context_version=task.context_version,
        kind="result", not_before=_now(), payload={
            "task_id": task.task_id, "event_id": body.event_id, "status": body.status,
            **task_origin(task), **outcome,
        },
    ))


async def release_stale_locks(session_factory) -> None:
    """Free passes and task submissions whose worker died; unconfirmed sends stay uncertain."""
    cutoff = _now() - timedelta(seconds=settings.agent_lock_stale_seconds)
    async with session_factory.begin() as session:
        await session.execute(update(AgentEvent).where(
            AgentEvent.status == "processing", AgentEvent.locked_at < cutoff,
        ).values(status="pending", lock_token=None, locked_at=None))
        # BotX cannot deduplicate a send whose outcome is unknown, so do not re-queue it.
        uncertain_send = or_(
            AgentAction.kind == "send_message",
            and_(AgentAction.kind == "confirm_question", AgentAction.payload["send_started"].as_boolean().is_(True)),
        )
        await session.execute(update(AgentAction).where(
            AgentAction.status == "processing", uncertain_send,
            AgentAction.locked_at < cutoff,
        ).values(status="uncertain", last_error="worker_lost", completed_at=_now(),
                 lock_token=None, locked_at=None))
        await session.execute(update(AgentAction).where(
            AgentAction.status == "processing", ~uncertain_send,
            AgentAction.locked_at < cutoff,
        ).values(status="pending", next_attempt_at=_now(), lock_token=None, locked_at=None))


async def claim_head_event(session, now: datetime, token: UUID) -> AgentEvent | None:
    """Lock the earliest due event that is not behind an unfinished earlier event of its dialog."""
    # Dead-letter events that used up their attempts instead of re-claiming them forever.
    await session.execute(update(AgentEvent).where(
        AgentEvent.status == "pending",
        AgentEvent.attempts >= settings.agent_event_max_attempts,
    ).values(status="dead", error="attempts_exhausted", processed_at=now, lock_token=None))
    earlier = AgentEvent.__table__.alias("earlier")
    blocked = select(earlier.c.id).where(
        earlier.c.conversation_id == AgentEvent.conversation_id,
        earlier.c.id < AgentEvent.id,
        or_(
            earlier.c.status == "processing",
            and_(earlier.c.status == "pending", earlier.c.not_before <= now),
        ),
    ).exists()
    event = await session.scalar(
        select(AgentEvent)
        .where(AgentEvent.status == "pending", AgentEvent.not_before <= now, ~blocked)
        .order_by(AgentEvent.id).limit(1)
        .with_for_update(skip_locked=True)
    )
    if event is None:
        return None
    event.status, event.locked_at, event.lock_token = "processing", now, token
    event.attempts += 1
    await session.flush()
    return event


async def process_next_event(session_factory, llm) -> bool:
    """Claim and run at most one pass. Returns True when an event was handled."""
    now, token = _now(), uuid4()
    async with session_factory.begin() as session:
        event = await claim_head_event(session, now, token)
        if event is None:
            return False
        conversation = await session.get(AgentConversation, event.conversation_id)
        if conversation is None:
            event.status, event.lock_token, event.error = "failed", None, "conversation_deleted"
            return True
        if event.context_version != conversation.context_version:
            event.status, event.error, event.processed_at = "skipped", "dialog_reset", now
            event.lock_token, event.locked_at = None, None
            return True
        if event.kind == "timer" and event.payload.get("schedule_version") != conversation.schedule_version:
            # The schedule changed after this timer was planned; it is stale.
            event.status, event.lock_token, event.processed_at = "skipped", None, now
            logger.info("Agent timer %s skipped: schedule version changed", event.id)
            return True
        if event.kind == "timer" and "initiator_huid" not in event.payload:
            event.status, event.error, event.processed_at = "skipped", "timer_origin_missing", now
            event.lock_token, event.locked_at = None, None
            await session.execute(update(AgentConversation).where(
                AgentConversation.conversation_id == conversation.conversation_id,
                AgentConversation.schedule_version == conversation.schedule_version,
            ).values(next_wake_at=None))
            return True
        agent = await session.get(Agent, conversation.agent_id)
        if not await dialog_binding_matches(session, agent, conversation):
            event.status, event.error, event.processed_at = "skipped", "dialog_binding_changed", now
            event.lock_token, event.locked_at = None, None
            return True
        current = await session.scalar(select(AgentPass).where(AgentPass.event_id == event.id))
        if current is None:
            current = AgentPass(
                event_id=event.id, conversation_id=event.conversation_id,
                prompt_revision=agent.prompt_revision,
            )
            session.add(current)
        # A retried pass keeps the revision it started with; attempts count every model call.
        current.status, current.error, current.finished_at = "processing", None, None
        await session.flush()
        work = None
        if conversation.bot_id is not None:
            work = await find_chat_work(session, conversation.bot_id, conversation.chat_id)
        planner_system_id = agent.planner_system_id if not agent.a2a_targets_configured else None
        if work is not None and (work.status != "active" or work.a2a_system_id != planner_system_id):
            planner_system_id = None
        if planner_system_id is not None and not await session.scalar(select(BotSystemAccess.id)
            .join(NotificationIntegration, NotificationIntegration.id == BotSystemAccess.system_id)
            .where(BotSystemAccess.internal_bot_id == conversation.internal_bot_id,
                   BotSystemAccess.system_id == planner_system_id, BotSystemAccess.enabled,
                   or_(NotificationIntegration.protocol == "a2a", NotificationIntegration.protocol.is_(None)),
                   NotificationIntegration.outbound_url.is_not(None))):
            planner_system_id = None
        targets = None if planner_system_id else []
        if agent.a2a_targets_configured and (work is None or work.status == "active"):
            allowed = (
                select(ExternalA2AAgent).join(AgentA2ATarget)
                .join(BotSystemAccess, BotSystemAccess.system_id == ExternalA2AAgent.integration_id)
                .where(BotSystemAccess.internal_bot_id == conversation.internal_bot_id, BotSystemAccess.enabled)
                .where(AgentA2ATarget.agent_id == agent.id).order_by(ExternalA2AAgent.id)
            )
            if work is not None:
                allowed = allowed.where(
                    ExternalA2AAgent.integration_id == work.a2a_system_id,
                )
            targets = [
                {"id": target.id, "name": target.name, "description": target.description}
                for target in await session.scalars(allowed)
            ]
        payload = dict(event.payload)
        if event.kind == "message":
            origin = {
                "initiator_huid": payload.get("sender_id"), "initiator_name": payload.get("sender_name"),
                "timezone": payload.get("sender_timezone"), "reply_to_message_id": payload.get("message_id"),
            }
        else:
            if event.kind == "result" and "reply_to_message_id" not in payload:
                original = await session.scalar(select(AgentTask).where(
                    AgentTask.task_id == payload.get("task_id"), AgentTask.conversation_id == event.conversation_id,
                ))
                if original is not None:
                    payload.update(task_origin(original))
            origin = {key: payload.get(key) for key in (
                "initiator_huid", "initiator_name", "timezone", "reply_to_message_id",
            )}
        origin["reply_to_message_id"] = _uuid(origin["reply_to_message_id"])
        snapshot = {
            "event_id": event.id, "pass_id": current.id, "revision": current.prompt_revision,
            "context_version": event.context_version,
            "agent_id": agent.id, "kind": event.kind, "payload": payload,
            "conversation_id": conversation.conversation_id, "chat_type": conversation.chat_type,
            "internal_bot_id": conversation.internal_bot_id, "bot_id": conversation.bot_id,
            "chat_id": conversation.chat_id, **origin, "llm_id": agent.llm_id, "a2a_targets": targets,
            "planner_system_id": planner_system_id,
            "work": {"external_id": work.external_id, "status": work.status} if work else None,
        }
    if snapshot["kind"] == "result":
        code = (snapshot["payload"].get("error") or {}).get("code")
        if isinstance(code, str) and code in A2A_INTERACTION_ERRORS:
            return await commit_decision(
                session_factory, snapshot, token, AgentDecision(message=A2A_INTERACTION_ERRORS[code]),
                model=None, preserve_schedule=True,
            )
    async with renew_event_lock(session_factory, snapshot["event_id"], token):
        try:
            client = await llm.client_for(snapshot["llm_id"]) if isinstance(llm, LLMRegistry) else llm
            async with asyncio.timeout(getattr(client, "timeout", None)):
                decision, model = await run_pass(session_factory, client, snapshot)
        except TimeoutError:
            error = LLMProviderError(LLMErrorCode.TIMEOUT, "Agent pass deadline exceeded", retryable=False)
            await finish_pass(session_factory, snapshot, token, error=describe_error(error))
            return True
        except Exception as exc:  # noqa: BLE001 - the failure must be recorded, not crash the loop
            await finish_pass(session_factory, snapshot, token, error=describe_error(exc))
            return True
        try:
            return await commit_decision(session_factory, snapshot, token, decision, model)
        except LLMOutputError as exc:
            if decision.task is not None:
                logger.warning("A2A task not queued pass_id=%s event_id=%s target_id=%s reason=%s",
                               snapshot["pass_id"], snapshot["event_id"], decision.task.target, exc)
            await finish_pass(session_factory, snapshot, token, error=describe_error(exc))
            return True


async def finish_pass(session_factory, snapshot: dict, token: UUID, *, error: str) -> None:
    async with session_factory.begin() as session:
        event = await _locked_event(session, snapshot, token)
        if event is None:
            return
        pass_ = await session.get(AgentPass, snapshot["pass_id"])
        if pass_ is not None:
            pass_.status, pass_.error, pass_.finished_at = "error", error, _now()
        event.status, event.lock_token, event.locked_at = "failed", None, None
        event.error, event.processed_at = error, _now()
    logger.error("Agent pass %s failed permanently: %s", snapshot["pass_id"], error)


async def retry_event(session, event_id: int) -> AgentEvent:
    """Return a failed, skipped or dead-lettered event to the queue after the cause is fixed."""
    event = await session.get(AgentEvent, event_id, with_for_update=True)
    if event is None:
        raise HTTPException(404, "Событие не найдено.")
    if event.status not in {"failed", "skipped", "dead"}:
        raise HTTPException(409, "Повторить можно только неудачное, пропущенное или исчерпавшее попытки событие.")
    event.status, event.error, event.lock_token = "pending", None, None
    event.attempts = 0
    event.not_before = _now()
    return event
