"""Shared primitives for the agent runtime modules.

``agents`` is a facade over these modules; keeping the logger name stable means
existing log filters and operators see one agent subsystem.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

logger = logging.getLogger("gateway.backend.agents")

MAX_TASK_CHARS = 20_000  # Pochemuchka rejects longer task texts (MAX_DURABLE_MESSAGE_CHARS).
MAX_MESSAGE_CHARS = 4000  # BotX notification bodies are limited to 4096 symbols.


def _now() -> datetime:
    return datetime.now(UTC)


def _uuid(value: object) -> UUID | None:
    try:
        return UUID(str(value))
    except (ValueError, TypeError):
        return None
