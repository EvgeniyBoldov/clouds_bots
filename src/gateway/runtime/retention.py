"""Bounded retention for caches that otherwise grow forever.

The first pass only expires ``inbound_events``, the BotX deduplication cache: a
row is needed until the message can no longer be redelivered. Delivery history
(``jobs``, ``agent_events``) is kept; it only gains time indexes so operators can
add retention policies later without a table scan.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select

from ..backend import metrics
from ..backend.config import settings
from ..backend.models import InboundEvent

logger = logging.getLogger("gateway")

BATCH_SIZE = 5000


async def cleanup_inbound_events(
    session_factory, *, now: datetime | None = None, batch_size: int = BATCH_SIZE,
) -> int:
    """Delete deduplication rows older than the retention window in bounded batches."""
    cutoff = (now or datetime.now(UTC)) - timedelta(
        seconds=settings.inbound_event_retention_seconds
    )
    deleted = 0
    while True:
        async with session_factory.begin() as session:
            ids = (await session.scalars(
                select(InboundEvent.id)
                .where(InboundEvent.created_at < cutoff)
                .order_by(InboundEvent.id)
                .limit(batch_size)
            )).all()
            if not ids:
                break
            result = await session.execute(delete(InboundEvent).where(InboundEvent.id.in_(ids)))
            deleted += result.rowcount or 0
        if len(ids) < batch_size:
            break
    if deleted:
        metrics.retention_deleted("inbound_events", deleted)
        logger.info("Retention removed %d inbound events older than %s", deleted, cutoff.isoformat())
    return deleted


async def cleanup_inbound_events_periodically(session_factory) -> None:
    while True:
        try:
            await cleanup_inbound_events(session_factory)
            metrics.heartbeat("retention")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Inbound-event retention failed")
        await asyncio.sleep(settings.retention_sweep_seconds)
