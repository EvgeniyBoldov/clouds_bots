"""Application composition root: lifespan, routers and worker startup."""
import asyncio
import logging
import time
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from pybotx import FastAPIBotAppConfig, setup_fastapi_bot

from . import db, security
from .backend import http_clients
from .backend.bot import account_provider, bot
from .backend.config import settings
from .backend.http_activity import admin_request_id
from .routers import (
    agents,
    bots,
    grants,
    inbound,
    integrations,
    internal_bots,
    llms,
    messages,
    system,
)
from .services.bootstrap import seed_bot_accounts
from .services.bots import load_accounts
from .worker import CredentialSyncWorker, SingleInstanceJobWorker

logger = logging.getLogger("gateway")

_SHUTDOWN_TIMEOUT_SECONDS = 10


def _warn_insecure_settings() -> None:
    if not settings.botx_verify_tls:
        logger.warning(
            "BotX TLS certificate verification is disabled; "
            "set GATEWAY_BOTX_VERIFY_TLS=true when CTS endpoints "
            "present trusted certificates"
        )
    if settings.skip_external_tls_verification:
        logger.warning(
            "TLS verification is disabled for REST and A2A by GATEWAY_EXTERNAL_VERIFY_TLS=false"
        )
    if settings.agent_llm_verify_tls is False:
        logger.warning(
            "TLS verification is disabled for LLM by GATEWAY_AGENT_LLM_VERIFY_TLS=false"
        )
    if not settings.admin_token:
        logger.warning("GATEWAY_ADMIN_TOKEN is empty; the admin API is disabled")
    elif not settings.admin_cookie_secure:
        logger.warning(
            "GATEWAY_ADMIN_COOKIE_SECURE is false; enable it when the admin UI is served over HTTPS"
        )
    if not settings.secret_encryption_key:
        logger.warning(
            "GATEWAY_SECRET_ENCRYPTION_KEY is not set; credentials are stored unencrypted"
        )
    if settings.docs_enabled:
        logger.warning(
            "Interactive API docs are enabled; set GATEWAY_DOCS_ENABLED=false in production"
        )


async def startup(application: FastAPI) -> None:
    _warn_insecure_settings()
    # Seed first (serialised by an advisory lock), then load the snapshot into
    # this process. Every replica keeps its own snapshot; CredentialSyncWorker
    # keeps it fresh after admin changes made on another replica.
    async with db.Session.begin() as session:
        await seed_bot_accounts(session)
    async with db.Session() as session:
        account_provider.replace_all(await load_accounts(session))
    application.state.workers = [
        asyncio.create_task(
            SingleInstanceJobWorker(bot).run(), name="gateway-jobs"
        ),
        asyncio.create_task(
            CredentialSyncWorker().run(), name="gateway-credentials"
        ),
    ]


async def shutdown(application: FastAPI) -> None:
    workers = list(getattr(application.state, "workers", []))
    for worker in workers:
        worker.cancel()
    if workers:
        _done, pending = await asyncio.wait(workers, timeout=_SHUTDOWN_TIMEOUT_SECONDS)
        for worker in _done:
            if worker.cancelled():
                continue
            error = worker.exception()
            if error is not None:
                logger.error("Background worker failed during shutdown: %r", error)
        for worker in pending:
            logger.warning(
                "Background worker did not stop within %ss; cancelling again",
                _SHUTDOWN_TIMEOUT_SECONDS,
            )
            worker.cancel()
        if pending:
            # Wait for cancellation to actually finish before the engine is disposed.
            await asyncio.gather(*pending, return_exceptions=True)
    await http_clients.aclose_all()
    await db.dispose_engine()


@asynccontextmanager
async def lifespan(application: FastAPI):
    await startup(application)
    try:
        yield
    finally:
        await shutdown(application)


def create_app() -> FastAPI:
    docs = settings.docs_enabled
    application = FastAPI(
        title="eXpress Bot Gateway",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    @application.middleware("http")
    async def identify_admin_request(request: Request, call_next):
        if not request.url.path.startswith("/api/v1/admin/"):
            return await call_next(request)
        request_id = str(uuid4())
        started = time.monotonic()
        context = admin_request_id.set(request_id)
        try:
            response = await call_next(request)
        finally:
            admin_request_id.reset(context)
        response.headers["X-Request-ID"] = request_id
        template = getattr(request.scope.get("route"), "path", "/api/v1/admin/*")
        logger.debug("Admin HTTP %s %s status=%s duration_ms=%d request_id=%s",
                     request.method, template, response.status_code,
                     round((time.monotonic() - started) * 1000), request_id)
        return response

    botx_config = FastAPIBotAppConfig(metrics_path=None)
    setup_fastapi_bot(application, bot=bot, config=botx_config)
    # Keep the SDK's status and callback routes. Our command handler waits for
    # the collector to commit the ingress transaction before acknowledging CTS.
    application.router.routes[:] = [
        route for route in application.router.routes
        if getattr(route, "path", None) != botx_config.command_path
    ]
    application.include_router(security.router)
    application.include_router(system.router)
    application.include_router(bots.router)
    application.include_router(internal_bots.router)
    application.include_router(agents.router)
    application.include_router(llms.router)
    application.include_router(grants.router)
    application.include_router(integrations.router)
    application.include_router(inbound.router)
    application.include_router(messages.router)
    return application


app = create_app()
