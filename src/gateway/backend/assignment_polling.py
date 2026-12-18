"""Poll existing ML Portal runs and acknowledge delivered events."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
from pybotx import InvalidBotXStatusCodeError
from sqlalchemy import or_, select

from . import metrics
from .assignment_delivery import _assignment_job_payload, _content, _reply_to_assignment
from .config import settings
from .integrations import ExternalSystem, bot_connection
from .models import AssignmentEvent, Bot, Job, KopatychRun, NotificationIntegration
from .portal import QUESTIONS, TERMINAL, PortalEvent, _portal

logger = logging.getLogger("gateway.backend.assignments")


async def _start_poll_delivery(session_factory, run: KopatychRun, event: PortalEvent, body: str) -> int | None:
    async with session_factory.begin() as session:
        current = await session.get(KopatychRun, run.request_id, with_for_update=True)
        if current is None or current.status == "delivery_uncertain" or current.cursor >= event.sequence:
            return None
        saved = await session.get(AssignmentEvent, (run.request_id, event.event_id))
        if saved is None:
            job = Job(
                bot_id=run.transport_bot_id, chat_id=run.chat_id,
                payload=_assignment_job_payload(run, event.event_id, event.kind, body),
            )
            session.add(job)
            session.add(AssignmentEvent(
                request_id=run.request_id, event_id=event.event_id, sequence=event.sequence,
                payload=event.model_dump(mode="json"),
            ))
        else:
            job = (await session.scalars(select(Job).where(
                Job.bot_id == run.transport_bot_id,
                Job.payload["request_id"].as_string() == str(run.request_id),
                Job.payload["event_id"].as_string() == str(event.event_id),
            ))).first()
            if job is None:
                # A previous crash may have saved the event without its job.
                job = Job(
                    bot_id=run.transport_bot_id, chat_id=run.chat_id,
                    payload=_assignment_job_payload(run, event.event_id, event.kind, body),
                )
                session.add(job)
        if run.bot_id is not None and job.status in {"polling", "uncertain"}:
            job.status = "uncertain"
            job.payload = {**job.payload, "delivery_error": "delivery_unconfirmed"}
            current.status = "delivery_uncertain"
            return None
        # Persist intent before sending to BotX. Test chat writes are locally idempotent.
        job.status = "polling"
        job.attempts = (job.attempts or 0) + 1
        job.payload = {**job.payload, "delivery_error": None}
        await session.flush()
        return job.id


async def _poll_run(session_factory, bot_client, request_id: UUID) -> None:
    async with session_factory() as session:
        run = await session.get(KopatychRun, request_id)
        if run is None or run.run_id is None or run.delivery_mode != "poll" or run.status == "delivery_uncertain":
            return
        run_id = run.run_id
        if run.bot_id is not None:
            bot = await session.get(Bot, run.bot_id)
            if not bot or not bot.enabled:
                return
        system = await session.get(NotificationIntegration, run.external_system_id)
        connection = await bot_connection(session, system, run.internal_bot_id)
        if connection is None:
            return
        client = _portal(connection, stored_url=run.portal_url)
        if client is None:
            return
    if run.pending_ack_id:
        await client.ack(run_id, run.pending_ack_id, run.last_message_id)
        async with session_factory.begin() as session:
            (await session.get(KopatychRun, request_id)).pending_ack_id = None
    if run.terminal:
        return
    events = await client.events(run)
    cursor = run.cursor
    for event in events:
        if event.sequence != cursor + 1:
            raise ValueError(
                f"Portal event sequence is not contiguous for request {request_id}: "
                f"expected {cursor + 1}, got {event.sequence}"
            )
        content = _content(event)
        pause_id = UUID(event.payload["pause_id"]) if event.kind in QUESTIONS else None
        response_type = event.payload.get("interaction", {}).get("response_schema", {}).get("type")
        message_id = None
        if content:
            job_id = await _start_poll_delivery(session_factory, run, event, content)
            if job_id is None:
                return
            try:
                message_id = await _reply_to_assignment(session_factory, bot_client, run, event.event_id, content)
            except Exception as exc:
                rejected = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)) or (
                    isinstance(exc, InvalidBotXStatusCodeError)
                    and 400 <= exc.response.status_code < 500 and exc.response.status_code != 408
                )
                uncertain = run.bot_id is not None and not rejected
                async with session_factory.begin() as session:
                    current = await session.get(KopatychRun, request_id, with_for_update=True)
                    job = await session.get(Job, job_id)
                    if job is not None:
                        job.status = "uncertain" if uncertain else "failed"
                        job.payload = {
                            **job.payload, "delivery_error": "delivery_unconfirmed" if uncertain else "send_failed",
                        }
                    if current is not None and uncertain:
                        current.status = "delivery_uncertain"
                raise
        async with session_factory.begin() as session:
            current = await session.get(KopatychRun, request_id)
            if current is None:
                return
            current.cursor = event.sequence
            current.status = "queued" if event.kind == "accepted" else event.kind
            current.pause_id = pause_id
            current.question_message_id = message_id if pause_id else None
            current.response_type = response_type if pause_id else None
            current.terminal = event.kind in TERMINAL
            if message_id is not None:
                current.last_message_id = message_id
                current.pending_ack_id = event.event_id
                saved = await session.get(AssignmentEvent, (request_id, event.event_id))
                if saved is not None:
                    saved.delivered_message_id = message_id
                job = await session.get(Job, job_id)
                if job is not None:
                    job.status = "completed"
                    job.payload = {
                        **job.payload, "delivered_at": datetime.now(UTC).isoformat(),
                        "delivered_message_id": str(message_id),
                    }
        if message_id:
            await client.ack(run_id, event.event_id, message_id)
            async with session_factory.begin() as session:
                (await session.get(KopatychRun, request_id)).pending_ack_id = None
        cursor = event.sequence
        if event.kind in TERMINAL:
            return


async def poll_portal_runs(session_factory, bot_client) -> None:
    while True:
        metrics.heartbeat("portal")
        try:
            async with session_factory.begin() as session:
                ready = (await session.scalars(select(KopatychRun).where(
                    KopatychRun.delivery_mode == "poll", KopatychRun.run_id.is_not(None),
                    KopatychRun.status != "delivery_uncertain",
                    or_(KopatychRun.terminal.is_(False), KopatychRun.pending_ack_id.is_not(None)),
                    KopatychRun.poll_after <= datetime.now(UTC),
                ).order_by(KopatychRun.poll_after).limit(10))).all()
                for run in ready:
                    run.poll_after = datetime.now(UTC) + timedelta(seconds=5)
                request_ids = [run.request_id for run in ready]
            for request_id in request_ids:
                try:
                    await _poll_run(session_factory, bot_client, request_id)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in (401, 403, 404, 422):
                        logger.warning(
                            "Kopatych polling rejected for request %s: HTTP %s %s",
                            request_id,
                            exc.response.status_code,
                            exc.response.text[:200],
                        )
                    else:
                        logger.warning(
                            "Kopatych polling failed for request %s", request_id, exc_info=True
                        )
                    async with session_factory.begin() as session:
                        row = await session.get(KopatychRun, request_id)
                        if row is not None:
                            row.poll_after = datetime.now(UTC) + timedelta(seconds=30)
                except (httpx.HTTPError, TimeoutError):
                    logger.warning(
                        "Kopatych polling transport error for request %s",
                        request_id,
                        exc_info=True,
                    )
                    async with session_factory.begin() as session:
                        row = await session.get(KopatychRun, request_id)
                        if row is not None:
                            row.poll_after = datetime.now(UTC) + timedelta(seconds=30)
                except Exception:
                    logger.exception("Kopatych polling crashed for request %s", request_id)
                    async with session_factory.begin() as session:
                        row = await session.get(KopatychRun, request_id)
                        if row is not None:
                            row.poll_after = datetime.now(UTC) + timedelta(seconds=30)
        except Exception:
            logger.exception("Kopatych poll failed")
        await asyncio.sleep(settings.worker_poll_seconds)
