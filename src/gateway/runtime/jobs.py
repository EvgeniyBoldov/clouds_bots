"""Background delivery loop: claim a job, run its handler and persist the outcome.

The loop itself only claims work and records results. Per-kind behaviour lives in
small handlers registered in ``_HANDLERS``; retry classification and payload
persistence are separate so new job types do not grow the loop again.
"""
import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from pybotx import (
    BubbleMarkup,
    CallbackNotReceivedError,
    InvalidBotXStatusCodeError,
    UnknownBotAccountError,
)
from pybotx.client.exceptions.base import BaseClientError
from sqlalchemy import or_, select, update

from .. import db
from ..backend import assignments, botx_client, credential_trace, metrics
from ..backend.chats import lock_chat, personal_chat_for_user, record_chat
from ..backend.config import settings
from ..backend.models import Bot, BotTestChat, Chat, ChatHistoryReset, InternalBot, Job, WorkRequest
from ..backend.test_chat import save_reply
from ..services.identity import botx_user_huid
from . import dispatch

logger = logging.getLogger("gateway")

# Delivery timeouts: how long the loop waits for the CTS round-trip before the
# send is classified as unconfirmed (and never retried). Kept as module
# constants with the historical values so retry semantics stay unchanged.
_NOTIFICATION_TIMEOUT_SECONDS = 30.0
_MESSAGE_SEND_TIMEOUT_SECONDS = 20.0

_NON_RETAINED_FIELDS = {
    "text", "reply", "button_source_id", "button_data", "sender_name",
    "sender_timezone", "sender_ad_login", "sender_ad_domain",
}


def terminal_job_payload(payload: dict) -> dict:
    excluded = {"effect_started"}
    if payload.get("retain_content") is False:
        excluded |= _NON_RETAINED_FIELDS
    return {key: value for key, value in payload.items() if key not in excluded}


@dataclass
class JobExecution:
    """Mutable state of one claimed job as it moves through its handler."""

    job_id: int
    bot_id: uuid.UUID
    chat_id: uuid.UUID
    payload: dict
    attempts: int
    output: str = ""
    bubbles: BubbleMarkup | None = None
    notification_confirmed: bool = False
    delivered_message_id: uuid.UUID | None = None
    created_chat_id: uuid.UUID | None = None
    created_members: list[dict] | None = None
    reply_to_log: str | None = None
    reply_id: uuid.UUID | None = None
    test_reply: str | None = None
    effect_started: bool = False

    @property
    def kind(self) -> str | None:
        return self.payload.get("kind")

    @property
    def user_huid(self) -> str | None:
        return self.payload.get("user_huid") if self.kind == "notification" else None


@dataclass
class JobOutcome:
    status: str
    delivery_error: str | None = None
    retry_at: datetime | None = None


JobHandler = Callable[
    [JobExecution, object, object, object], Awaitable[None]
]


async def deliver_notification(
    bot_id: uuid.UUID,
    chat_id: uuid.UUID,
    text: str,
    cts_url: str,
    secret_key: str,
) -> None:
    """Send a notification straight to CTS through the gateway's own BotX client."""
    async with botx_client.BotXClient(
        bot_id=bot_id, cts_url=cts_url, secret_key=secret_key
    ) as client:
        await client.send_notification(chat_id, text)


async def process_create_chat_job(
    session_factory, payload: dict, *, execution: JobExecution | None = None,
) -> tuple[uuid.UUID, list[dict]]:
    """Создать чат по заданию: резолвит почты, создаёт чат, назначает админов.

    Возвращает (chat_id, участники). Весь исходный JSON сохраняется в карточке
    чата (``settings``), откуда бот читает данные в будущих сообщениях.
    """
    request = payload["request"]
    bot_id = uuid.UUID(payload["bot_id"])
    async with session_factory() as session:
        bot = await session.get(Bot, bot_id)
        if not bot or not bot.enabled or not bot.cts_url or not bot.secret_key:
            raise ValueError("Chat-creation BotX is unavailable")
    work_id = uuid.UUID(payload["work_request_id"]) if payload.get("work_request_id") else None
    trace_ids = {"job_id": execution.job_id if execution else None, "work_request_id": work_id, "bot_id": bot_id}
    credential_trace.trace(
        "gateway_chat_job_started", **trace_ids, attempt=execution.attempts if execution else None,
        member_count=len(request["users"]),
    )
    chat_id = uuid.UUID(payload["chat_id"]) if payload.get("chat_id") else None
    members: list[dict] = payload.get("members", [])
    if work_id:
        async with session_factory() as session:
            work = await session.get(WorkRequest, work_id)
            if not work or work.status != "pending" or work.bot_id != bot_id:
                raise ValueError("Work request is unavailable")
            chat_id, members = work.chat_id, work.members
    async with botx_client.BotXClient(
        bot_id=bot_id, cts_url=bot.cts_url, secret_key=bot.secret_key
    ) as client:
        if chat_id is None:
            for user in request["users"]:
                resolved = await client.find_user_by_email(user["mail"])
                if resolved is None:
                    raise ValueError(f"User {user['mail']} was not found on this eXpress server")
                members.append({
                    "mail": user["mail"],
                    "user_huid": str(botx_user_huid(resolved)),
                    "role": user["role"],
                })
            if execution is not None:
                await _start_effect(session_factory, execution)
            chat_id = await client.create_chat(
                request["chat_name"], "group_chat",
                [uuid.UUID(member["user_huid"]) for member in members],
            )
            credential_trace.trace("gateway_botx_chat_created", **trace_ids, chat_id=chat_id)
            if work_id or execution is not None:
                # Persist the chat before administrator setup so recovery can resume there.
                async with session_factory.begin() as session:
                    if execution is not None:
                        record = await _locked_job(session, execution)
                        if record is None:
                            raise RuntimeError(f"Lost job claim after chat creation: {execution.job_id}")
                        record.chat_id = chat_id
                        record.payload = {
                            **execution.payload, "chat_id": str(chat_id), "members": members,
                        }
                    if work_id:
                        work = await session.get(WorkRequest, work_id, with_for_update=True)
                        if not work or work.status != "pending":
                            raise ValueError("Work request is unavailable")
                        work.chat_id, work.members = chat_id, members
                if execution is not None:
                    execution.effect_started = False
                    execution.created_chat_id, execution.created_members = chat_id, members
        admins = [uuid.UUID(member["user_huid"]) for member in members if member["role"] == "admin"]
        if admins:
            await client.add_chat_admins(chat_id, admins)
            credential_trace.trace("gateway_botx_admins_added", **trace_ids, chat_id=chat_id, count=len(admins))
    async with session_factory.begin() as session:
        chat = await record_chat(session, bot_id, chat_id, "group")
        chat.settings = {
            **chat.settings,
            "create_request": request,
            "create_members": members,
        }
    credential_trace.trace("gateway_chat_committed", **trace_ids, chat_id=chat_id, member_count=len(members))
    return chat_id, members


def _botx_unavailable(exc: Exception) -> bool:
    """Доступность CTS: таймауты, обрывы связи и серверные ошибки — лечится повтором."""
    if isinstance(
        exc, (botx_client.BotXConnectionError, botx_client.BotXTimeoutError, TimeoutError)
    ):
        return True
    return isinstance(exc, botx_client.BotXHTTPError) and exc.status_code >= 500


def _transport_phase(exc: BaseException) -> str | None:
    """Classify a transport failure by whether the request may have reached the peer.

    ``connect`` means the connection was never established, so repeating is safe.
    ``unconfirmed`` means the request may have been accepted but the answer was
    lost (read/write timeout, reset after send); a retry would duplicate it.
    """
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
            return "connect"
        if isinstance(
            cause,
            (
                httpx.ReadTimeout,
                httpx.WriteTimeout,
                httpx.ReadError,
                httpx.WriteError,
                httpx.RemoteProtocolError,
                CallbackNotReceivedError,
            ),
        ):
            return "unconfirmed"
        cause = cause.__cause__
    if isinstance(exc, TimeoutError):
        # ``asyncio.wait_for`` around a send cannot tell us whether BotX accepted it.
        return "unconfirmed"
    return None


def _classify_failure(
    exc: Exception, attempts: int, user_huid: str | None, *, effect_started: bool,
) -> JobOutcome:
    """Map a failure to a job outcome.

    ``effect_started`` is required so a new caller cannot silently park every
    error as ``uncertain``: it must state whether the handler may have already
    reached BotX.
    """
    phase = _transport_phase(exc)
    http_status = None
    if isinstance(exc, botx_client.BotXHTTPError):
        http_status = exc.status_code
    elif isinstance(exc, InvalidBotXStatusCodeError):
        http_status = exc.response.status_code
    rejected = (http_status is not None and 400 <= http_status < 500 and http_status != 408) or (
        http_status is None and isinstance(exc, (BaseClientError, UnknownBotAccountError))
    )
    if effect_started and (phase == "unconfirmed" or (phase is None and not rejected)):
        # The message may already be in the chat; retrying would duplicate it.
        timed_out = isinstance(exc, (
            TimeoutError, httpx.TimeoutException, botx_client.BotXTimeoutError, CallbackNotReceivedError,
        ))
        return JobOutcome("uncertain", "timeout" if timed_out else "send_failed")
    if _botx_unavailable(exc) or phase is not None or http_status == 429 or (http_status or 0) >= 500:
        # Доступность BotX: повторяем с нарастающей паузой, пока CTS
        # не ответит; задание не теряется.
        return JobOutcome(
            "pending",
            "botx_unavailable",
            datetime.now(UTC) + timedelta(seconds=min(15 * 2 ** min(max(attempts - 1, 0), 5), 300)),
        )
    if http_status in {401, 403}:
        # Авторизация отклонена CTS: повторы бессмысленны.
        return JobOutcome(
            "failed",
            "botx_unauthorized" if http_status == 401 else "botx_forbidden",
        )
    outcome = JobOutcome(
        "pending" if attempts < 3 else "failed",
        "timeout" if isinstance(exc, TimeoutError) else "send_failed",
    )
    if user_huid and isinstance(exc, botx_client.BotXHTTPError) and exc.status_code == 404:
        outcome.delivery_error = "chat_not_found"
    return outcome


async def _run_test_message(
    execution: JobExecution, session, bot_client, session_factory
) -> None:
    async with session.begin():
        test_chat = await session.get(BotTestChat, execution.chat_id)
        internal_bot = (
            await session.get(InternalBot, test_chat.internal_bot_id)
            if test_chat
            else None
        )
    if internal_bot is not None:
        execution.test_reply = await dispatch.dispatch_queued_message(
            internal_bot, execution.bot_id, execution.chat_id,
            {**execution.payload, "job_id": execution.job_id},
            session=session,
        )


async def _run_assignment_event(
    execution: JobExecution, session, bot_client, session_factory
) -> None:
    execution.delivered_message_id = await assignments.deliver_assignment_event(
        session_factory, bot_client, execution.payload,
        before_send=lambda: _start_effect(session_factory, execution),
    )


async def _run_create_chat(
    execution: JobExecution, session, bot_client, session_factory
) -> None:
    execution.created_chat_id, execution.created_members = await process_create_chat_job(
        session_factory, execution.payload, execution=execution,
    )


async def _run_template_message(
    execution: JobExecution, session, bot_client, session_factory
) -> None:
    async with session.begin():
        internal_bot = await session.scalar(
            select(InternalBot).where(InternalBot.botx_id == execution.bot_id)
        )
    if internal_bot is None:
        # The bot was deleted or detached after the message was queued: the job
        # is dropped instead of failing forever, but the operator must see it.
        logger.warning(
            "Queued message dropped: no internal bot is attached to bot_id=%s job_id=%s",
            execution.bot_id, execution.job_id,
        )
        metrics.ingress_dropped("no_internal_bot")
        return
    if (
        execution.payload.get("internal_bot_id")
        and execution.payload["internal_bot_id"] != str(internal_bot.id)
    ):
        logger.warning(
            "Queued message dropped: internal bot %s no longer owns bot_id=%s job_id=%s",
            execution.payload["internal_bot_id"], execution.bot_id, execution.job_id,
        )
        metrics.ingress_dropped("internal_bot_mismatch")
        return
    if execution.payload.get("is_group") and not internal_bot.groups_enabled:
        logger.info(
            "Queued message dropped: group messages are disabled for internal bot %s job_id=%s",
            internal_bot.id, execution.job_id,
        )
        metrics.ingress_dropped("groups_disabled")
        return
    reply = await dispatch.dispatch_queued_reply(
        internal_bot, execution.bot_id, execution.chat_id,
        {**execution.payload, "job_id": execution.job_id},
        session=session,
    )
    execution.output, execution.bubbles = reply.text or "", reply.bubbles


async def _run_plain_text(
    execution: JobExecution, session, bot_client, session_factory
) -> None:
    execution.output = execution.payload["text"]


_HANDLERS: dict[str | None, JobHandler] = {
    "test_message": _run_test_message,
    "assignment_event": _run_assignment_event,
    "create_chat": _run_create_chat,
    "summary": _run_template_message,
    "message": _run_template_message,
}


async def _deliver(execution: JobExecution, session, bot_client, session_factory=None) -> None:
    if not execution.output:
        return
    if execution.kind == "notification":
        async with session.begin():
            bot_record = await session.get(Bot, execution.bot_id)
            if (
                not bot_record
                or not bot_record.enabled
                or not bot_record.cts_url
                or not bot_record.secret_key
            ):
                raise ValueError("Notification BotX is unavailable")
            if execution.user_huid:
                execution.chat_id = await personal_chat_for_user(
                    session, bot_record, uuid.UUID(execution.user_huid)
                )
            cts_url, secret_key = bot_record.cts_url, bot_record.secret_key
        await _start_effect(session_factory or db.Session, execution)
        await asyncio.wait_for(
            deliver_notification(
                execution.bot_id,
                execution.chat_id,
                execution.output,
                cts_url,
                secret_key,
            ),
            timeout=_NOTIFICATION_TIMEOUT_SECONDS,
        )
        execution.notification_confirmed = True
    else:
        execution.reply_to_log = execution.output
        markup = {"bubbles": execution.bubbles} if execution.bubbles is not None else {}
        await _start_effect(session_factory or db.Session, execution)
        execution.reply_id = await asyncio.wait_for(
            bot_client.send_message(
                bot_id=execution.bot_id,
                chat_id=execution.chat_id,
                body=execution.output,
                **markup,
            ),
            timeout=_MESSAGE_SEND_TIMEOUT_SECONDS,
        )


async def _locked_job(session, execution: JobExecution) -> Job | None:
    return await session.scalar(select(Job).where(
        Job.id == execution.job_id, Job.status == "processing", Job.attempts == execution.attempts,
    ).with_for_update())


async def _start_effect(session_factory, execution: JobExecution) -> None:
    # Synthetic executions are used by callers that send outside the job queue.
    if execution.job_id:
        async with session_factory.begin() as session:
            record = await _locked_job(session, execution)
            if record is None or record.payload.get("effect_started"):
                raise RuntimeError(f"Lost job claim before external effect: {execution.job_id}")
            record.chat_id = execution.chat_id
            record.payload = {**record.payload, "effect_started": True}
    execution.effect_started = True


async def _mark_delivered(session_factory, execution: JobExecution) -> None:
    """Persist the send receipt before the final status write.

    If the process dies between delivery and ``_persist``, recovery uses this
    marker to record ``uncertain`` instead of sending the message a second time.
    """
    message_id = execution.delivered_message_id or execution.reply_id
    if message_id is None and not execution.notification_confirmed:
        return
    async with session_factory.begin() as session:
        record = await _locked_job(session, execution)
        if record is None:
            return
        record.payload = {
            **record.payload,
            "delivered_at": datetime.now(UTC).isoformat(),
            **({"delivered_message_id": str(message_id)} if message_id is not None else {}),
        }


async def _persist(
    session, execution: JobExecution, outcome: JobOutcome
) -> None:
    async with session.begin():
        record = await _locked_job(session, execution)
        if record is None:
            return
        if execution.kind == "test_message":
            if outcome.status == "failed":
                execution.test_reply = (
                    "Не удалось обработать сообщение. "
                    "Подробности в журнале шлюза."
                )
            if execution.test_reply:
                await lock_chat(session, execution.bot_id, execution.chat_id)
                reset = await session.get(ChatHistoryReset, (execution.bot_id, execution.chat_id))
                if reset is None or execution.job_id >= reset.job_id:
                    await save_reply(
                        session, execution.chat_id, execution.test_reply,
                        delivery_key=f"job:{execution.job_id}",
                    )
        if execution.delivered_message_id is not None:
            await assignments.record_assignment_delivery(
                session, execution.payload, execution.delivered_message_id
            )
        if execution.kind == "message" and outcome.status == "failed":
            await assignments.mark_admission_failed(
                session, execution.bot_id, execution.payload.get("message_id")
            )
        if outcome.delivery_error == "chat_not_found":
            await session.execute(update(Chat).where(
                Chat.bot_id == execution.bot_id,
                Chat.chat_id == execution.chat_id,
                Chat.user_huid == uuid.UUID(execution.user_huid),
            ).values(available=False))
        record.status = outcome.status
        record.retry_at = outcome.retry_at
        if execution.kind == "notification":
            record.chat_id = execution.chat_id
        if execution.kind == "create_chat":
            if work_id := execution.payload.get("work_request_id"):
                work = await session.get(WorkRequest, uuid.UUID(work_id), with_for_update=True)
                if work and work.status == "pending":
                    if outcome.status == "completed":
                        work.status = "active"
                    elif outcome.status in {"failed", "uncertain"}:
                        work.status, work.error = outcome.status, outcome.delivery_error
            if execution.created_chat_id is not None:
                record.chat_id = execution.created_chat_id
            record.payload = {
                **execution.payload,
                **(
                    {
                        "chat_id": str(execution.created_chat_id),
                        "members": execution.created_members,
                    }
                    if execution.created_chat_id is not None
                    else {}
                ),
                **(
                    {"delivery_error": outcome.delivery_error}
                    if outcome.delivery_error
                    else {}
                ),
                **(
                    {"delivered_at": datetime.now(UTC).isoformat()}
                    if outcome.status == "completed"
                    else {}
                ),
            }
        elif execution.kind in {"notification", "assignment_event"}:
            record.payload = {
                **execution.payload,
                **(
                    {"delivery_error": outcome.delivery_error}
                    if outcome.delivery_error
                    else {}
                ),
                **(
                    {"delivered_at": datetime.now(UTC).isoformat()}
                    if outcome.status == "completed"
                    else {}
                ),
                **(
                    {"delivered_message_id": str(execution.delivered_message_id)}
                    if execution.delivered_message_id is not None
                    else {}
                ),
            }
        elif (
            execution.payload.get("retain_content") is False
            and outcome.status in {"completed", "failed", "uncertain"}
        ):
            record.payload = terminal_job_payload(execution.payload)
        if execution.reply_to_log is not None:
            record.payload = {
                **record.payload,
                "bot_reply": True,
                "delivery_error": outcome.delivery_error,
                **(
                    {"delivery_text": execution.reply_to_log}
                    if execution.payload.get("retain_content") is not False
                    else {}
                ),
                **(
                    {
                        "delivered_at": datetime.now(UTC).isoformat(),
                        "delivered_message_id": str(execution.reply_id),
                    }
                    if outcome.status == "completed"
                    else {}
                ),
            }
        if "effect_started" in record.payload:
            record.payload = {key: value for key, value in record.payload.items() if key != "effect_started"}


async def _claim(session_factory) -> JobExecution | None:
    """Claim one due job in its own short transaction.

    Committing before the handler runs means a slow or failed handler never holds
    the row lock, and the reaper can recover a crash without the worker's own
    transaction getting in the way.
    """
    async with session_factory() as session, session.begin():
        job = await session.scalar(select(Job).where(
            Job.status == "pending",
            or_(Job.retry_at.is_(None), Job.retry_at <= datetime.now(UTC)),
        ).order_by(Job.id).with_for_update(skip_locked=True).limit(1))
        if job is None:
            return None
        job.status = "processing"
        job.attempts += 1
        return JobExecution(
            job_id=job.id,
            bot_id=job.bot_id,
            chat_id=job.chat_id,
            payload=job.payload,
            attempts=job.attempts,
        )


async def process_jobs(bot_client, session_factory=None):
    session_factory = session_factory or db.Session
    while True:
        metrics.heartbeat("jobs")
        execution = await _claim(session_factory)
        if execution is None:
            await asyncio.sleep(settings.worker_poll_seconds)
            continue

        # Each phase owns a session: handlers only read, delivery commits its own
        # side effects, and the job outcome is persisted in a fresh transaction.
        try:
            async with session_factory() as session:
                handler = _HANDLERS.get(execution.kind)
                if handler is None:
                    await _run_plain_text(execution, session, bot_client, session_factory)
                else:
                    await handler(execution, session, bot_client, session_factory)
            async with session_factory() as session:
                await _deliver(execution, session, bot_client, session_factory)
        except Exception as exc:  # noqa: BLE001 - any failure must be recorded, not crash the loop
            outcome = _classify_failure(
                exc, execution.attempts, execution.user_huid, effect_started=execution.effect_started,
            )
            logger.warning(
                "Job %s delivery failed (attempt %d): %r",
                execution.job_id, execution.attempts, exc,
            )
        else:
            try:
                await _mark_delivered(session_factory, execution)
            except Exception:
                logger.warning(
                    "Job %s was delivered but its receipt marker could not be stored",
                    execution.job_id,
                    exc_info=True,
                )
            outcome = JobOutcome("completed")
            logger.info("Job %s delivered to chat %s", execution.job_id, execution.chat_id)

        if outcome.status == "failed":
            logger.error(
                "Job %s failed permanently after %d attempts",
                execution.job_id, execution.attempts,
            )
        if execution.kind == "create_chat":
            credential_trace.trace(
                "gateway_chat_job_outcome", job_id=execution.job_id, attempt=execution.attempts,
                work_request_id=execution.payload.get("work_request_id"),
                chat_id=execution.created_chat_id, status=outcome.status,
                error_code=outcome.delivery_error, retry_at=outcome.retry_at,
            )
        for attempt in range(1, 4):
            try:
                async with session_factory() as session:
                    await _persist(session, execution, outcome)
                break
            except Exception:
                if attempt == 3:
                    logger.critical(
                        "Job %s: status %r could not be persisted after %d attempts",
                        execution.job_id, outcome.status, attempt,
                        exc_info=True,
                    )
                    raise
                logger.warning(
                    "Job %s: persisting status %r failed (attempt %d); retrying",
                    execution.job_id, outcome.status, attempt,
                    exc_info=True,
                )
                await asyncio.sleep(settings.worker_poll_seconds * attempt)
