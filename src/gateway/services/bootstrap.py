"""Idempotent startup bootstrap for BotX accounts configured via environment.

``GATEWAY_BOT_ACCOUNTS_JSON`` is a convenience for deployments that do not use
the admin UI. Multiple replicas start at the same time, so the seed runs under a
transaction-level PostgreSQL advisory lock: the first replica creates the rows,
the rest observe them and leave them untouched.
"""
import json
import logging
import uuid

from sqlalchemy import text

from .. import db
from ..backend.config import settings
from ..backend.models import Bot, InternalBot

logger = logging.getLogger("gateway")

# Separate from the worker singleton lock; this one only serialises seeding.
BOOTSTRAP_ADVISORY_LOCK = 73412020


def bootstrap_items() -> list[dict]:
    try:
        items = json.loads(settings.bot_accounts_json)
    except json.JSONDecodeError as exc:
        raise RuntimeError("GATEWAY_BOT_ACCOUNTS_JSON must contain valid JSON") from exc
    if not isinstance(items, list):
        raise TypeError("GATEWAY_BOT_ACCOUNTS_JSON must be a JSON array")
    return items


async def seed_bot_accounts(session) -> None:
    """Create bots from configuration; safe to run concurrently on replicas."""
    if db.engine.dialect.name == "postgresql":
        await session.execute(
            text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"),
            {"key": BOOTSTRAP_ADVISORY_LOCK},
        )
    for item in bootstrap_items():
        ident = uuid.UUID(item["bot_id"])
        record = await session.get(Bot, ident)
        if not record:
            record = Bot(
                id=ident,
                name=item.get("name", str(ident)),
                enabled=item.get("enabled", True),
                default_handler=item.get("default_handler", "echo"),
                cts_url=item.get("cts_url"),
                secret_key=item.get("secret_key"),
            )
            session.add(record)
            await session.flush()
            session.add(InternalBot(
                id=record.id,
                botx_id=record.id,
                name=record.name,
                template_id=record.template_id,
                default_handler=record.default_handler,
            ))
        elif not record.cts_url or not record.secret_key:
            record.cts_url = item.get("cts_url")
            record.secret_key = item.get("secret_key")
            record.name = item.get("name", record.name)
            record.enabled = item.get("enabled", record.enabled)
            record.default_handler = item.get(
                "default_handler", record.default_handler
            )
