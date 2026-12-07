"""Shared outbound HTTP transports.

Creating an ``httpx.AsyncClient`` per call repeats DNS resolution and a TLS
handshake for every message. These clients live for the whole process and are
safe for concurrent use; callers must not close them. ``aclose_all`` runs on
application shutdown.

Clients are keyed by the only settings that differ between modules: certificate
verification and ``trust_env``. Timeouts and headers stay per request so one
pool serves BotX, REST and A2A traffic.
"""
from __future__ import annotations

import asyncio
import logging
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

logger = logging.getLogger("gateway")

_clients: dict[tuple[bool, bool], httpx.AsyncClient] = {}
_loop: asyncio.AbstractEventLoop | None = None


class _RejectResponseCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False


def get_client(*, verify: bool = True, trust_env: bool = False) -> httpx.AsyncClient:
    """Return the process-wide client for this TLS/proxy configuration."""
    global _loop
    loop = asyncio.get_running_loop()
    if loop is not _loop:
        # A new event loop (tests, worker restart) cannot reuse clients bound
        # to the previous one. The old loop is normally already finished, so
        # its transports are collected by the garbage collector.
        _clients.clear()
        _loop = loop
    key = (bool(verify), bool(trust_env))
    client = _clients.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            verify=verify, trust_env=trust_env, follow_redirects=False,
            # A pool is shared even when the callers authenticate as different accounts.
            cookies=CookieJar(policy=_RejectResponseCookies()),
        )
        _clients[key] = client
    return client


async def aclose_all() -> None:
    """Close every pooled client; called once during application shutdown."""
    global _loop
    for key, client in list(_clients.items()):
        try:
            await client.aclose()
        except Exception:
            logger.warning("Could not close shared HTTP client %r", key, exc_info=True)
    _clients.clear()
    _loop = None
