"""Action delivery: BotX messages and A2A task submission/polling."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from pybotx import (
    BotXMethodCallbackNotFoundError,
    BubbleMarkup,
    CallbackNotReceivedError,
    InvalidBotXStatusCodeError,
)
from pybotx.client.exceptions.callbacks import BotXMethodFailedCallbackReceivedError
from sqlalchemy import or_, select, update
from sqlalchemy.orm import undefer

from .a2a import (
    A2AClient,
    A2ATaskOutcome,
    A2AWaitingConfirmation,
    A2AWaitingInput,
    TaskSubmissionRejected,
    a2a_tasks_url,
    task_payload,
)
from .a2a_run_token import RunCredentialError
from .agent_common import _now, _uuid, logger
from .agent_confirmations import (
    clear_finished_bearer,
    close_pause,
    close_pauses,
    closed_question_text,
    confirmation_bubbles,
    queue_pause,
    queue_question_update,
)
from .agent_events import accept_result, task_origin
from .agent_locks import _locked_action, dialog_binding_matches
from .agent_passes import target_label
from .chats import lock_chat
from .config import settings
from .integrations import ExternalSystem
from .models import (
    Agent,
    AgentAction,
    AgentConfirmation,
    AgentConversation,
    AgentEvent,
    AgentMessage,
    AgentPass,
    AgentTask,
    ExternalA2AAgent,
    NotificationIntegration,
)
from .run_credentials import _run_credentials_for_task, resolve_identity_mail
from .test_chat import save_reply


async def deliver_next_action(session_factory, bot_client) -> bool:
    """Deliver at most one pending action. Returns True when an action was handled."""
    now, token = _now(), uuid4()
    async with session_factory.begin() as session:
        due = (AgentAction.status == "pending", AgentAction.next_attempt_at <= now)
        candidate = (await session.execute(select(
            AgentAction.id, AgentAction.kind, AgentAction.conversation_id,
        ).where(*due).order_by(AgentAction.next_attempt_at, AgentAction.id).limit(1))).first()
        if candidate is None:
            return False
        checks_dialog = candidate.kind in {"send_message", "submit_task", "confirm_question"}
        conversation = None
        if checks_dialog:
            # Clearing a dialog can null out message_ref on its actions. Take
            # the dialog lock first, in the same order as that transaction.
            conversation = await session.get(
                AgentConversation, candidate.conversation_id, with_for_update={"key_share": True},
            )
        action = await session.scalar(select(AgentAction).where(
            AgentAction.id == candidate.id, *due,
        ).with_for_update(skip_locked=True))
        if action is None:
            return False
        if checks_dialog:
            version = await session.scalar(select(AgentEvent.context_version).join(
                AgentPass, AgentPass.event_id == AgentEvent.id,
            ).where(AgentPass.id == action.pass_id))
            agent = await session.get(Agent, conversation.agent_id) if conversation is not None else None
            if (conversation is None or version != conversation.context_version
                    or not await dialog_binding_matches(session, agent, conversation)):
                action.status, action.completed_at, action.last_error = "skipped", now, "dialog_changed"
                if action.kind == "submit_task":
                    task = await session.scalar(select(AgentTask).where(
                        AgentTask.task_id == action.task_id,
                    ).with_for_update())
                    if task is not None and task.status == "pending":
                        task.status, task.finished_at = "cancelled", now
                return True
        action.status, action.locked_at, action.lock_token = "processing", now, token
        action.attempts += 1
        await session.flush()
        snapshot = {
            "id": action.id, "kind": action.kind, "dedup_key": action.dedup_key, "attempts": action.attempts,
            "payload": dict(action.payload), "bot_id": action.bot_id, "chat_id": action.chat_id,
            "task_id": action.task_id,
            "pass_id": action.pass_id,
            "conversation_id": action.conversation_id,
            "internal_bot_id": conversation.internal_bot_id if conversation is not None else None,
            "context_version": conversation.context_version if conversation is not None else None,
        }
    if snapshot["kind"] == "send_message":
        return await _deliver_message(session_factory, snapshot, token, bot_client)
    if snapshot["kind"] == "confirm_question":
        return await _deliver_question(session_factory, snapshot, token, bot_client)
    if snapshot["kind"] == "confirm_update":
        return await _deliver_confirmation_update(session_factory, snapshot, token, bot_client)
    logger.debug("A2A action %s pass_id=%s kind=%s task_id=%r attempt=%s",
                 snapshot["id"], snapshot["pass_id"], snapshot["kind"], snapshot["task_id"], snapshot["attempts"])
    if snapshot["kind"] == "poll_task":
        return await _poll_task(session_factory, snapshot, token)
    if snapshot["kind"] == "confirm_response":
        return await _deliver_confirmation_response(session_factory, snapshot, token)
    return await _deliver_task(session_factory, snapshot, token)


async def _deliver_message(session_factory, snapshot: dict, token: UUID, bot_client) -> bool:
    payload = snapshot["payload"]
    try:
        if payload.get("test_chat"):
            async with session_factory.begin() as session:
                # /clear takes the same lock before deleting test chat history.
                await lock_chat(session, snapshot["internal_bot_id"], snapshot["chat_id"])
                conversation = await session.get(AgentConversation, snapshot["conversation_id"])
                skipped = conversation is None or snapshot["context_version"] != conversation.context_version
                if not skipped:
                    delivered = await save_reply(
                        session, snapshot["chat_id"], payload["text"], delivery_key=snapshot["dedup_key"],
                    )
            if skipped:
                return await _finish_action(session_factory, snapshot, token, "skipped", "dialog_changed")
        elif snapshot["kind"] == "confirm_question":
            delivered = await _send_question(session_factory, bot_client, snapshot, token)
        else:
            delivered = await _send_botx_message(bot_client, snapshot)
    except Exception as exc:  # noqa: BLE001 - any failure must be recorded, not crash the loop
        if isinstance(exc, (TimeoutError, httpx.TimeoutException, CallbackNotReceivedError)) and not (
            snapshot["kind"] == "confirm_question" and isinstance(exc, (httpx.ConnectTimeout, httpx.PoolTimeout))
        ):
            # BotX cannot deduplicate a send whose outcome is unknown.
            receipt = exc.sync_id if isinstance(exc, CallbackNotReceivedError) else None
            return await _finish_action(session_factory, snapshot, token, "uncertain", "timeout", receipt)
        error = f"{type(exc).__name__}: {exc}"[:2000]
        if snapshot["kind"] == "confirm_question":
            if isinstance(exc, BotXMethodFailedCallbackReceivedError):
                return await _finish_action(
                    session_factory, snapshot, token, "failed", error, close_question=True,
                )
            rejected = isinstance(exc, InvalidBotXStatusCodeError) and 400 <= exc.response.status_code < 500
            not_connected = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
            if not (rejected or not_connected):
                return await _finish_action(session_factory, snapshot, token, "uncertain", error)
        if snapshot["attempts"] < settings.agent_message_max_attempts:
            logger.warning("Agent action %s send failed (attempt %s): %s", snapshot["id"], snapshot["attempts"], error)
            return await _reschedule_action(session_factory, snapshot, token, error, min(2 ** (snapshot["attempts"] - 1), 60))
        return await _finish_action(
            session_factory, snapshot, token, "failed", error, close_question=True,
        )
    delivered_id = _uuid(delivered)
    if snapshot["kind"] == "confirm_question" and delivered_id is None:
        return await _finish_action(session_factory, snapshot, token, "uncertain", "missing_message_id")
    return await _finish_action(session_factory, snapshot, token, "completed", None, delivered_id)


async def _send_question(session_factory, bot_client, snapshot: dict, token: UUID) -> UUID | None:
    payload = snapshot["payload"]
    markup = {}
    if payload.get("response_type", "boolean") == "boolean":
        markup = {"bubbles": confirmation_bubbles(payload["pause_id"])}
    sync_id = await asyncio.wait_for(bot_client.send_message(
        bot_id=snapshot["bot_id"], chat_id=snapshot["chat_id"], body=payload["text"],
        wait_callback=False, callback_timeout=20, **markup,
    ), timeout=20)
    if (sync_id := _uuid(sync_id)) is None:
        return None
    # CTS can deliver the question before the callback arrives. Make real replies
    # match immediately and retain the ID across a restart during callback wait.
    async with session_factory.begin() as session:
        action = await _locked_action(session, snapshot, token)
        if action is not None:
            # Persist the send receipt even if the callback later fails: the
            # question is in the chat and operators may need to reconcile it.
            action.delivered_message_id = sync_id
            await _bind_question_id(session, snapshot, sync_id)
    try:
        # The SDK alarm normally bounds this wait; keep an explicit deadline too
        # in case the alarm was already consumed by another path.
        callback = await asyncio.wait_for(
            bot_client.wait_botx_method_callback(sync_id), timeout=20,
        )
    except (TimeoutError, BotXMethodCallbackNotFoundError) as exc:
        # The question was delivered; only its receipt is missing.
        raise CallbackNotReceivedError(sync_id) from exc
    if callback.status == "error":
        raise BotXMethodFailedCallbackReceivedError(callback)
    return sync_id


def _pause_key(snapshot: dict) -> tuple[str, UUID]:
    return snapshot["task_id"], UUID(snapshot["payload"]["pause_id"])


async def _bind_question_id(session, snapshot: dict, sync_id: UUID) -> None:
    # Use the same task lock as pause admission and terminal callbacks.
    await session.scalar(select(AgentTask.id).where(
        AgentTask.task_id == snapshot["task_id"],
    ).with_for_update())
    pause = await session.get(AgentConfirmation, _pause_key(snapshot))
    if pause is not None and pause.question_message_id is None:
        pause.question_message_id = sync_id
        if pause.closed_at is not None:
            await queue_question_update(session, pause, closed_question_text(pause))


async def _deliver_question(session_factory, snapshot: dict, token: UUID, bot_client) -> bool:
    async with session_factory.begin() as session:
        action = await _locked_action(session, snapshot, token)
        if action is None:
            return True
        status = await session.scalar(select(AgentTask.status).where(
            AgentTask.task_id == snapshot["task_id"],
        ).with_for_update())
        pause = await session.get(AgentConfirmation, _pause_key(snapshot))
        if (
            pause is None or status != "submitted" or pause.closed_at is not None
            or pause.expires_at.replace(tzinfo=UTC) <= _now() or pause.question_message_id is not None
        ):
            action.status, action.lock_token, action.locked_at = "completed", None, None
            action.last_error, action.completed_at = None, _now()
            return True
        action.payload = action.payload | {
            "send_started": True, "buttons": pause.response_type == "boolean",
        }
    return await _deliver_message(session_factory, snapshot, token, bot_client)


async def _deliver_confirmation_update(session_factory, snapshot: dict, token: UUID, bot_client) -> bool:
    payload = snapshot["payload"]
    try:
        await asyncio.wait_for(bot_client.edit_message(
            bot_id=snapshot["bot_id"], sync_id=UUID(payload["message_id"]),
            body=payload["text"], bubbles=BubbleMarkup(),
        ), timeout=20)
    except Exception as exc:  # noqa: BLE001 - edits can safely be replayed
        error = f"{type(exc).__name__}: {exc}"[:2000]
        if snapshot["attempts"] < settings.agent_message_max_attempts:
            delay = min(2 ** (snapshot["attempts"] - 1), 60)
            return await _reschedule_action(session_factory, snapshot, token, error, delay)
        return await _finish_action(session_factory, snapshot, token, "failed", error)
    return await _finish_action(session_factory, snapshot, token, "completed", None)


async def _send_botx_message(bot_client, snapshot: dict) -> UUID | None:
    payload = snapshot["payload"]
    if (reply_to := _uuid(payload.get("reply_to_message_id"))) is not None:
        try:
            return await asyncio.wait_for(bot_client.reply_message(
                bot_id=snapshot["bot_id"], sync_id=reply_to, body=payload["text"],
                metadata={"agent_action": snapshot["dedup_key"]},
            ), timeout=20)
        except InvalidBotXStatusCodeError as exc:
            if (exc.response.status_code != 404
                    or not exc.response.request.url.path.endswith("/api/v4/botx/events/reply_event")):
                raise
            logger.info("Agent action %s: BotX reply_event returned HTTP 404; sending to chat %s",
                        snapshot["id"], snapshot["chat_id"])
    return await asyncio.wait_for(bot_client.send_message(
        bot_id=snapshot["bot_id"], chat_id=snapshot["chat_id"], body=payload["text"],
    ), timeout=20)


async def _task_client(session_factory, task_id: str, endpoint: str | None = None) -> tuple[AgentTask, A2AClient]:
    async with session_factory() as session:
        task = await session.scalar(select(AgentTask).options(
            undefer(AgentTask.confirmation_bearer),
        ).where(AgentTask.task_id == task_id))
        target, system = None, None
        if task and task.a2a_target is not None:
            target = await session.get(ExternalA2AAgent, task.a2a_target["id"])
            if target is not None:
                system = await session.get(NotificationIntegration, target.integration_id)
        elif task and task.external_system_id:
            system = await session.get(NotificationIntegration, task.external_system_id)
    if task is None:
        raise TaskSubmissionRejected("task_missing", "Поручение больше не существует.", 404)
    if task.a2a_target is not None:
        if target is None or system is None or target.integration_id != task.external_system_id:
            raise TaskSubmissionRejected("a2a_target_unavailable", "Маршрут выбранного агента A2A больше не доступен.", 404)
        if task.a2a_target.get("shared_connection"):
            if system.protocol != "a2a" or target.endpoint is not None:
                raise TaskSubmissionRejected("a2a_target_unavailable", "Внешняя система агента A2A больше не доступна.", 404)
            if (task.status == "pending" or task.allow_confirmation or task.allow_input) and (
                not target.slug or target.slug != task.a2a_target.get("slug")
            ):
                raise TaskSubmissionRejected("a2a_target_unavailable", "Слаг выбранного агента A2A изменился.", 404)
            connection = ExternalSystem.from_record(system)
        else:
            connection = ExternalSystem(
                target.integration_id, target.name, target.endpoint, "bearer", target.token,
                verify_tls=system.verify_tls, source=target.a2a_source,
                a2a_confirmation_enabled=system.a2a_confirmation_enabled,
                a2a_input_enabled=system.a2a_input_enabled,
            ) if target.endpoint else None
        if connection is None:
            raise TaskSubmissionRejected("a2a_target_unavailable", "Адрес приёма поручения A2A изменился.", 404)
    elif system and system.protocol != "rest" and system.outbound_url:
        connection = ExternalSystem.from_record(system)
    else:
        raise TaskSubmissionRejected("portal_not_configured", "Внешняя система A2A не настроена для этого поручения.", 404)
    if task.confirmation_bearer is not None:
        connection = replace(connection, auth_type="bearer", _token=task.confirmation_bearer)
    try:
        allow_custom_path = task.a2a_target is not None or (system is not None and system.protocol == "a2a")
        client = A2AClient(connection, allow_custom_path=allow_custom_path)
        if task.a2a_target is not None:
            selected_endpoint = task.a2a_target["endpoint"]
            if selected_endpoint != connection.url and (
                a2a_tasks_url(selected_endpoint, allow_custom_path=True) != client.url
            ):
                raise TaskSubmissionRejected("a2a_target_unavailable", "Адрес приёма поручения A2A изменился.", 404)
    except ValueError as exc:
        raise TaskSubmissionRejected("portal_not_configured", str(exc), 422) from exc
    endpoint = task.confirmation_endpoint or endpoint
    if endpoint is not None:
        # Already submitted tasks poll the URL used for POST as long as it still matches the connection.
        if endpoint not in (client.url, connection.url):
            raise TaskSubmissionRejected("a2a_target_unavailable", "Адрес приёма поручения A2A изменился.", 404)
        client.url = endpoint
    return task, client


async def _select_interaction_modes(
    session_factory, snapshot: dict, token: UUID, task: AgentTask, client: A2AClient,
) -> bool:
    if not snapshot["payload"].get("confirmation_eligible"):
        return True
    async with session_factory.begin() as session:
        action = await _locked_action(session, snapshot, token)
        stored = await session.get(AgentTask, task.id, with_for_update=True)
        if action is None or stored is None or stored.status != "pending":
            return False
        stored.allow_confirmation = task.allow_confirmation = (
            client.system.a2a_confirmation_enabled and client.system.auth_type == "bearer"
        )
        stored.allow_input = task.allow_input = client.system.a2a_input_enabled and client.system.auth_type == "bearer"
        if stored.allow_confirmation or stored.allow_input:
            stored.confirmation_endpoint = client.url
            stored.confirmation_bearer = client.system.token
        # The selection and the credentials survive a lost response or a worker restart.
        action.payload = {key: value for key, value in action.payload.items() if key != "confirmation_eligible"}
    return True


async def _deliver_task(session_factory, snapshot: dict, token: UUID) -> bool:
    logger.info("A2A submission started pass_id=%s action_id=%s task_id=%r attempt=%s",
                snapshot["pass_id"], snapshot["id"], snapshot["task_id"], snapshot["attempts"])
    stage = "resolve_connection"
    try:
        task, client = await _task_client(session_factory, snapshot["task_id"])
        if not await _select_interaction_modes(session_factory, snapshot, token, task, client):
            return await _finish_action(session_factory, snapshot, token, "completed", None)
        recovered = False
        if snapshot["payload"].get("recover_before_polling"):
            stage = "recover_poll"
            try:
                await client.poll(task.task_id, task.conversation_id)
                recovered = True
            except TaskSubmissionRejected as exc:
                if exc.status_code != 404:
                    raise
        if not recovered:
            # The initiator is part of the task's idempotency key. Resolve
            # email once, before the first POST, and reuse it on retries.
            if task.initiator_mail:
                mail_lookup = "reuse_saved_mail"
            elif client.system.auth_type != "bearer":
                mail_lookup = "skip_non_bearer"
            elif snapshot["attempts"] != 1:
                mail_lookup = "skip_retry"
            else:
                mail_lookup = "resolve_from_botx"
            identity = task.initiator_identity or {}
            logger.info(
                "A2A initiator identity task_id=%r bot_id=%s attempt=%s huid_present=%s "
                "name_present=%s ad_login_present=%s ad_domain_present=%s mail_lookup=%s",
                task.task_id, task.bot_id, snapshot["attempts"], bool(task.initiator_huid),
                bool(task.initiator_name), bool(identity.get("ad_login")), bool(identity.get("ad_domain")),
                mail_lookup,
            )
            if mail_lookup == "resolve_from_botx":
                mail = await resolve_identity_mail(session_factory, task)
                if mail is not None:
                    async with session_factory.begin() as session:
                        action = await _locked_action(session, snapshot, token)
                        stored = await session.get(AgentTask, task.id, with_for_update=True)
                        if action is None or stored is None or stored.status != "pending":
                            return True
                        stored.initiator_mail = task.initiator_mail = mail
            stage = "prepare_credentials"
            credentials = await _run_credentials_for_task(session_factory, task, client)
            body = task_payload(task, client.source, credentials=credentials)
            logger.info(
                "A2A submission identity task_id=%r conversation_id=%r bot_id=%s chat_id=%s user_huid=%s "
                "integration_id=%s agent=%r auth_type=%s "
                "user_fields=%r mail_present=%s data_fields=%r referenced_context_fields=%r "
                "allow_confirmation=%s allow_input=%s "
                "credential_storage=%s credential_sources=%r",
                task.task_id, body["conversation_id"], task.bot_id, task.chat_id, _uuid(task.initiator_huid),
                client.system.id, body.get("agent"), client.system.auth_type,
                sorted(body["user"]), "mail" in body["user"], sorted(body["data"]),
                sorted(body["data"].get("referenced_context") or {}),
                bool(body.get("allow_confirmation")), bool(body.get("allow_input")),
                "work_request" if task.work_request_id is not None else "chat",
                [(item["source_slug"], item["auth_type"]) for item in (credentials or ())],
            )
            stage = "submit"
            await client.submit(body)
    except TaskSubmissionRejected as exc:
        http_status = exc.status_code if stage in {"submit", "recover_poll"} else None
        logger.warning("A2A submission rejected pass_id=%s action_id=%s task_id=%r stage=%s "
                       "http_status=%s code=%r",
                       snapshot["pass_id"], snapshot["id"], snapshot["task_id"], stage, http_status, exc.code)
        logger.debug("A2A rejection detail task_id=%r detail=%r", snapshot["task_id"], exc.message, exc_info=True)
        return await _reject_task(session_factory, snapshot, token, exc.code, exc.message)
    except RunCredentialError as exc:
        # Broken chat meta or connection cannot heal on a retry; the task fails terminally.
        logger.warning("A2A submission rejected pass_id=%s action_id=%s task_id=%r stage=%s "
                       "code='run_credential_invalid' error=%s",
                       snapshot["pass_id"], snapshot["id"], snapshot["task_id"], stage, exc)
        return await _reject_task(session_factory, snapshot, token, "run_credential_invalid", str(exc))
    except Exception as exc:  # noqa: BLE001 - the failure must be recorded, not crash the loop
        logger.debug("A2A submission failed action_id=%s task_id=%r error=%r",
                     snapshot["id"], snapshot["task_id"], exc, exc_info=True)
        error = f"{type(exc).__name__}: {exc}"[:2000]
        if snapshot["attempts"] < settings.agent_task_max_attempts:
            # Same interval growth as the portal's sender: 5 * 2**(attempts-1) seconds.
            delay = min(5 * 2 ** (snapshot["attempts"] - 1), 3600)
            await _reschedule_action(session_factory, snapshot, token, error, delay)
            logger.warning("A2A submission retry scheduled task_id=%r stage=%s attempt=%s delay_s=%s error=%s",
                           snapshot["task_id"], stage, snapshot["attempts"], delay, type(exc).__name__)
            return True
        logger.warning("A2A submission attempts exhausted task_id=%r stage=%s attempts=%s error=%s",
                       snapshot["task_id"], stage, snapshot["attempts"], type(exc).__name__)
        return await _reject_task(session_factory, snapshot, token, "delivery_failed",
                                  "Исполнитель A2A не принял поручение после нескольких попыток.")
    async with session_factory.begin() as session:
        action = await _locked_action(session, snapshot, token)
        if action is None:
            return True
        current = await session.get(AgentTask, task.id, with_for_update=True)
        if current is not None and current.status == "pending":
            current.status, current.delivered_at = "submitted", _now()
            session.add(AgentAction(
                pass_id=action.pass_id, conversation_id=current.conversation_id, kind="poll_task",
                dedup_key=f"poll:{current.task_id}", task_id=current.task_id,
                bot_id=current.bot_id, chat_id=current.chat_id, payload={"endpoint": client.url},
                next_attempt_at=_now() + timedelta(seconds=settings.agent_task_poll_seconds),
            ))
        action.status, action.lock_token, action.locked_at = "completed", None, None
        action.last_error, action.completed_at = None, _now()
    logger.info("A2A submission recorded pass_id=%s action_id=%s task_id=%r task_status=%s recovered=%s",
                snapshot["pass_id"], snapshot["id"], task.task_id, current.status if current else None, recovered)
    return True


async def _poll_task(session_factory, snapshot: dict, token: UUID) -> bool:
    async with session_factory() as session:
        status = await session.scalar(select(AgentTask.status).where(AgentTask.task_id == snapshot["task_id"]))
    if status != "submitted":  # A legacy callback may have already resolved this task.
        return await _finish_action(session_factory, snapshot, token, "completed", None)
    try:
        task, client = await _task_client(session_factory, snapshot["task_id"], snapshot["payload"].get("endpoint"))
        result = await client.poll(task.task_id, task.conversation_id)
    except TaskSubmissionRejected as exc:
        logger.debug("A2A poll rejected action_id=%s task_id=%r status=%s code=%r detail=%r",
                     snapshot["id"], snapshot["task_id"], exc.status_code, exc.code, exc.message, exc_info=True)
        return await _reject_task(session_factory, snapshot, token, exc.code, exc.message)
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("A2A poll failed action_id=%s task_id=%r error=%r",
                     snapshot["id"], snapshot["task_id"], exc, exc_info=True)
        if snapshot["attempts"] < settings.agent_task_max_attempts:
            delay = min(5 * 2 ** (snapshot["attempts"] - 1), 3600)
            return await _reschedule_action(session_factory, snapshot, token, f"{type(exc).__name__}: {exc}"[:2000], delay)
        return await _reject_task(session_factory, snapshot, token, "a2a_poll_failed",
                                  "Не удалось получить результат поручения A2A после нескольких попыток.")
    async with session_factory.begin() as session:
        action = await _locked_action(session, snapshot, token)
        if action is None:
            return True
        current = await session.get(AgentTask, task.id, with_for_update=True)
        action.lock_token, action.locked_at, action.last_error = None, None, None
        if current is not None and current.status == "submitted":
            if not isinstance(result, A2ATaskOutcome):
                if current.allow_confirmation or current.allow_input:
                    if isinstance(result, A2AWaitingConfirmation) and current.allow_confirmation:
                        active, response_type = result.confirmation, "boolean"
                    elif isinstance(result, A2AWaitingInput) and current.allow_input:
                        active, response_type = result.input, "text"
                    else:
                        active, response_type = None, None
                    if active is not None and active.expires_at > _now() and response_type is not None:
                        await close_pauses(session, current.task_id, active.pause_id)
                        await queue_pause(session, current, action, active, response_type)
                    else:
                        await close_pauses(session, current.task_id)
                action.status, action.attempts = "pending", 0
                action.next_attempt_at = _now() + timedelta(seconds=settings.agent_task_poll_seconds)
                return True
            await accept_result(session, task.external_system_id, result)
        action.status, action.completed_at = "completed", _now()
    return True


async def _deliver_confirmation_response(session_factory, snapshot: dict, token: UUID) -> bool:
    key = _pause_key(snapshot)
    async with session_factory() as session:
        pause = await session.get(AgentConfirmation, key, options=[undefer(AgentConfirmation.decision_text)])
    if pause is None or pause.decision_event_id is None:
        return await _finish_action(session_factory, snapshot, token, "failed", "confirmation_missing")
    is_text = pause.response_type == "text"
    value = pause.decision_text if is_text else pause.decision_value
    if value is None:
        return await _finish_action(session_factory, snapshot, token, "failed", "response_missing")
    error = notice = None
    reconcile = False
    try:
        task, client = await _task_client(session_factory, key[0])
        if (
            task.external_system_id != pause.external_system_id
            or task.confirmation_endpoint is None or task.confirmation_bearer is None
        ):
            raise TaskSubmissionRejected("confirmation_route_changed", "Маршрут подтверждения изменился.", 404)
        await client.respond(task.task_id, {
            "event_id": str(pause.decision_event_id), "pause_id": str(pause.pause_id), "value": value,
        })
        reconcile = True
    except TaskSubmissionRejected as exc:
        error = f"{exc.code}: HTTP {exc.status_code}"
        reconcile = exc.status_code == 409
        if exc.status_code == 422:
            notice = ("Portal отклонил формат ответа на уточнение." if is_text
                      else "Portal отклонил формат ответа на подтверждение операции.")
        elif not reconcile:
            notice = ("Не удалось передать ответ на уточнение в Portal." if is_text
                      else "Не удалось передать ответ на подтверждение операции в Portal.")
    except (httpx.HTTPError, ValueError) as exc:
        error = type(exc).__name__
        if snapshot["attempts"] < settings.agent_task_max_attempts:
            delay = min(5 * 2 ** (snapshot["attempts"] - 1), 3600)
            return await _reschedule_action(session_factory, snapshot, token, error, delay)
        notice = "Не удалось получить подтверждение доставки ответа от Portal."
    async with session_factory.begin() as session:
        action = await _locked_action(session, snapshot, token)
        if action is None:
            return True
        task = await session.scalar(select(AgentTask).where(AgentTask.task_id == key[0]).with_for_update())
        if task is not None:
            current = await session.get(AgentConfirmation, key)
            if current is not None:
                now = _now()
                current.decision_finished_at = now
                if error is not None:
                    status_text = notice or closed_question_text(current)
                elif is_text:
                    status_text = "Ответ на уточнение отправлен."
                else:
                    status_text = "Операция подтверждена." if current.decision_value else "Операция отклонена."
                if is_text:
                    current.decision_text = None
                await close_pause(session, current, status_text)
                await clear_finished_bearer(session, task)
                if notice is not None:
                    session.add(AgentAction(
                        pass_id=action.pass_id, conversation_id=task.conversation_id, kind="send_message",
                        dedup_key=f"confirm-error:{current.decision_event_id}", task_id=task.task_id,
                        bot_id=task.bot_id, chat_id=task.chat_id,
                        payload={"text": notice, "reply_to_message_id": str(current.question_message_id)},
                    ))
        action.status, action.lock_token, action.locked_at = ("failed" if error else "completed"), None, None
        action.last_error, action.completed_at = error, _now()
    if reconcile:
        async with session_factory.begin() as session:
            await session.execute(update(AgentAction).where(
                AgentAction.task_id == key[0], AgentAction.kind == "poll_task", AgentAction.status == "pending",
            ).values(next_attempt_at=_now()))
    return True


async def _reject_task(session_factory, snapshot: dict, token: UUID,
                       code: str, message: str) -> bool:
    """Record a terminal transport failure and wake the agent with the error."""
    outcome = {"error": {"code": code, "message": message}}
    async with session_factory.begin() as session:
        action = await _locked_action(session, snapshot, token)
        if action is None:
            return True
        current = await session.scalar(select(AgentTask).where(AgentTask.task_id == action.task_id).with_for_update())
        is_poll = action.kind == "poll_task"
        expected = "submitted" if is_poll else "pending"
        if current is not None and current.status == expected:
            current.status = "poll_failed" if is_poll else "delivery_failed"
            current.result, current.finished_at = outcome, _now()
            phase = "poll" if is_poll else "delivery"
            source_key = f"result:{current.task_id}:{phase}:{current.id}"
            if await session.scalar(select(AgentEvent.id).where(AgentEvent.source_key == source_key)) is None:
                session.add(AgentEvent(
                    conversation_id=current.conversation_id, source_key=source_key, kind="result",
                    context_version=current.context_version,
                    not_before=_now(),
                    payload={"task_id": current.task_id, "status": "failed",
                             **task_origin(current), **outcome},
                ))
        action.status, action.lock_token, action.locked_at = "failed", None, None
        action.last_error, action.completed_at = f"{code}: {message}"[:2000], _now()
    return True


async def _reschedule_action(session_factory, snapshot: dict, token: UUID, error: str, delay: float) -> bool:
    async with session_factory.begin() as session:
        action = await _locked_action(session, snapshot, token)
        if action is None:
            return True
        action.status, action.lock_token, action.locked_at = "pending", None, None
        action.next_attempt_at, action.last_error = _now() + timedelta(seconds=delay), error
        if action.kind == "confirm_question":
            action.payload = action.payload | {"send_started": False}
    return True


async def _finish_action(session_factory, snapshot: dict, token: UUID, status: str,
                         error: str | None, delivered: UUID | None = None, *,
                         close_question: bool = False) -> bool:
    async with session_factory.begin() as session:
        action = await _locked_action(session, snapshot, token)
        if action is None:
            return True
        action.status, action.lock_token, action.locked_at = status, None, None
        action.last_error, action.completed_at = error, _now()
        if delivered is not None:
            # ``uncertain`` keeps the ID so operators can reconcile a send whose
            # receipt was lost; the status still marks it unconfirmed.
            action.delivered_message_id = delivered
            if action.kind == "confirm_question":
                await _bind_question_id(session, snapshot, delivered)
            if status == "completed" and action.message_ref:
                outgoing = await session.get(AgentMessage, action.message_ref)
                if outgoing is not None:
                    outgoing.message_id = delivered
        if close_question and action.kind == "confirm_question":
            await _close_failed_question(session, snapshot)
    if status == "completed":
        logger.info("Agent action %s delivered (%s)", snapshot["id"], snapshot["kind"])
    else:
        logger.warning("Agent action %s ended as %s: %s", snapshot["id"], status, error)
    return True


async def _close_failed_question(session, snapshot: dict) -> None:
    """Close an undeliverable pause so a reply cannot land after delivery failed."""
    # Same task lock order as pause admission and terminal callbacks.
    await session.scalar(select(AgentTask.id).where(
        AgentTask.task_id == snapshot["task_id"],
    ).with_for_update())
    pause = await session.get(AgentConfirmation, _pause_key(snapshot))
    if pause is not None:
        await close_pause(session, pause, closed_question_text(pause))


async def retry_action(session, action_id: int) -> AgentAction:
    """Re-queue a failed or uncertain action for another delivery with the same durable key.

    Task submission is idempotent by task_id. A retried BotX send may duplicate the
    message; the operator reconciles uncertain sends before retrying them.
    """
    action = await session.get(AgentAction, action_id, with_for_update=True)
    if action is None:
        raise HTTPException(404, "Действие не найдено.")
    if action.status not in {"failed", "uncertain"}:
        raise HTTPException(409, "Повторить можно только неудачное или неподтверждённое действие.")
    if action.kind == "confirm_response" or (action.kind == "confirm_question" and action.status == "uncertain"):
        raise HTTPException(409, "Повтор этого действия подтверждения недоступен.")
    if action.task_id:
        task = await session.scalar(select(AgentTask).where(AgentTask.task_id == action.task_id).with_for_update())
        if task is not None and task.status == "delivery_failed":
            task.status, task.result, task.finished_at = "pending", None, None
        if action.kind == "poll_task":
            action.attempts = 0
            if task is not None and task.status == "poll_failed":
                task.status, task.result, task.finished_at = "submitted", None, None
        if action.kind == "confirm_question":
            pause = await session.get(AgentConfirmation, (action.task_id, UUID(action.payload["pause_id"])))
            if pause is not None and pause.closed_at is None and pause.decision_event_id is None:
                pause.question_message_id = None
    action.status, action.lock_token, action.locked_at = "pending", None, None
    if action.kind == "confirm_question":
        action.payload = action.payload | {"send_started": False}
    action.next_attempt_at = _now()
    return action


async def agent_journal(
    session, agent_id: int, before_id: int | None = None, limit: int = 50, *,
    reference: str | None = None, status: str | None = None, kind: str | None = None,
    since: datetime | None = None, until: datetime | None = None,
) -> dict:
    """Events with their pass, actions and task: wake reason, dialog, revision, delivery outcome."""
    query = (
        select(AgentEvent, AgentConversation.chat_id)
        .join(AgentConversation, AgentConversation.conversation_id == AgentEvent.conversation_id)
        .where(AgentConversation.agent_id == agent_id)
    )
    if before_id is not None:
        query = query.where(AgentEvent.id < before_id)
    if status:
        query = query.where(AgentEvent.status == status)
    if kind:
        query = query.where(AgentEvent.kind == kind)
    if since:
        query = query.where(AgentEvent.created_at >= since)
    if until:
        query = query.where(AgentEvent.created_at < until)
    if reference:
        task_pass = select(AgentAction.pass_id).where(AgentAction.task_id == reference)
        matches = [
            AgentEvent.conversation_id == reference,
            AgentEvent.payload["task_id"].as_string() == reference,
            AgentEvent.id.in_(select(AgentPass.event_id).where(AgentPass.id.in_(task_pass))),
        ]
        if reference.isascii() and reference.isdecimal() and len(reference) <= 10 and int(reference) <= 2_147_483_647:
            matches.append(AgentEvent.id == int(reference))
        try:
            matches.append(AgentConversation.chat_id == UUID(reference))
        except ValueError:
            pass
        query = query.where(or_(*matches))
    rows = (await session.execute(query.order_by(AgentEvent.id.desc()).limit(limit + 1))).all()
    page = rows[:limit]
    event_ids = [event.id for event, _ in page]
    passes = {}
    actions: dict[int, list[AgentAction]] = {}
    tasks: dict[str, AgentTask] = {}
    if event_ids:
        passes = {p.event_id: p for p in (await session.scalars(
            select(AgentPass).where(AgentPass.event_id.in_(event_ids))
        )).all()}
        if passes:
            for action in (await session.scalars(
                select(AgentAction).where(AgentAction.pass_id.in_([p.id for p in passes.values()]))
                .order_by(AgentAction.id)
            )).all():
                actions.setdefault(action.pass_id, []).append(action)
        task_ids = {action.task_id for items in actions.values() for action in items if action.task_id}
        task_ids |= {event.payload.get("task_id") for event, _ in page if event.kind == "result"}
        if task_ids:
            tasks = {task.task_id: task for task in (await session.scalars(
                select(AgentTask).where(AgentTask.task_id.in_(task_ids))
            )).all()}
    entries = []
    for event, chat_id in page:
        pass_ = passes.get(event.id)
        pass_actions = actions.get(pass_.id, []) if pass_ else []
        task = tasks.get(event.payload.get("task_id")) if event.kind == "result" else None
        if task is None:
            task = next((tasks[a.task_id] for a in pass_actions if a.task_id and a.task_id in tasks), None)
        entries.append({
            "event": {
                "id": event.id, "kind": event.kind, "status": event.status, "attempts": event.attempts,
                "created_at": event.created_at, "not_before": event.not_before, "processed_at": event.processed_at,
                "error": event.error, "conversation_id": event.conversation_id, "chat_id": str(chat_id),
                **({"text": event.payload.get("text"), "sender_id": event.payload.get("sender_id"),
                    "sender_name": event.payload.get("sender_name")} if event.kind == "message" else {}),
                **({"result_status": event.payload.get("status"), "task_id": event.payload.get("task_id"),
                    "error_detail": event.payload.get("error")} if event.kind == "result" else {}),
            },
            "pass": None if pass_ is None else {
                "id": pass_.id, "status": pass_.status, "prompt_revision": pass_.prompt_revision,
                "attempts": pass_.attempts, "model": pass_.model, "decision": pass_.decision,
                "error": pass_.error, "started_at": pass_.started_at, "finished_at": pass_.finished_at,
            },
            "actions": [{
                "id": action.id, "kind": action.kind, "status": action.status, "attempts": action.attempts,
                "last_error": action.last_error, "task_id": action.task_id,
                "delivered_message_id": action.delivered_message_id, "text": action.payload.get("text"),
                "completed_at": action.completed_at,
            } for action in pass_actions],
            "task": None if task is None else {
                "task_id": task.task_id, "status": task.status, "text": task.text,
                "initiator_huid": task.initiator_huid, "result": task.result, "created_at": task.created_at,
                "a2a_target": target_label(task.a2a_target),
                "integration_id": task.external_system_id,
                "bot_id": task.bot_id,
                "delivered_at": task.delivered_at,
                "finished_at": task.finished_at,
            },
        })
    return {"entries": entries, "next_before_id": page[-1][0].id if len(rows) > limit else None}
