"""Bounded, process-local HTTP diagnostics for the administrator UI."""

import asyncio
import time
from collections import deque
from collections.abc import Awaitable
from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import uuid4

import httpx

from . import metrics

admin_request_id: ContextVar[str | None] = ContextVar("admin_request_id", default=None)
_entries: deque[dict] = deque(maxlen=500)


async def observe_http(
    service: str,
    method: str,
    route: str,
    response: Awaitable[httpx.Response],
    **references: str | int | None,
) -> httpx.Response:
    """Capture the outcome and caller-supplied IDs without URLs, headers or bodies."""
    started = time.monotonic()
    entry = {
        "id": str(uuid4()),
        "parent_id": admin_request_id.get(),
        "created_at": datetime.now(UTC),
        "service": service,
        "method": method,
        "route": route,
        "references": {key: value for key, value in references.items() if value is not None},
    }
    try:
        result = await response
        entry["http_status"] = result.status_code
        return result
    except (httpx.HTTPError, asyncio.CancelledError) as exc:
        entry["error"] = type(exc).__name__
        raise
    finally:
        entry["duration_ms"] = round((time.monotonic() - started) * 1000)
        metrics.observe_outcome(
            service,
            method,
            str(entry["http_status"]) if "http_status" in entry else entry.get("error", "unknown"),
            entry["duration_ms"] / 1000,
        )
        _entries.appendleft(entry)


def recent_http(service: str | None = None, reference: str | None = None) -> list[dict]:
    return [
        entry for entry in _entries
        if (not service or service == entry["service"])
        and (not reference or reference in (
            entry["id"], entry["parent_id"], *map(str, entry["references"].values())
        ))
    ]
