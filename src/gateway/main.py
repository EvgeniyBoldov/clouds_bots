"""ASGI entry point and backward-compatible import surface.

The application itself is assembled in :mod:`gateway.app` from routers
(:mod:`gateway.routers`), domain services (:mod:`gateway.services`) and the
worker (:mod:`gateway.worker`). This module keeps the historical
``gateway.main:app`` target working for uvicorn, deployment manifests and tests.
"""
import logging

from .app import app, create_app, lifespan, shutdown, startup
from .backend.bot import account_provider, bot
from .backend.config import settings
from .backend.models import Bot
from .db import Session, engine
from .routers.bots import (
    create_bot,
    create_botx,
    list_bot_templates,
    update_bot_template,
)
from .runtime.dispatch import (
    dispatch_internal_bot_message,
    dispatch_queued_message,
    dispatch_template_message,
    legacy_summary,
    resolve_handler,
    system_connection,
)
from .runtime.jobs import (
    deliver_notification,
    process_create_chat_job,
    process_jobs,
)
from .schemas import (
    AgentRequest,
    BotCreateRequest,
    BotTemplateUpdate,
    BotTestMessageRequest,
    BotXCreateRequest,
    BotXNotifyRequest,
    BotXSecretKeyRequest,
    BotXUpdateRequest,
    ChatMemberRequest,
    ChatMessageRequest,
    ChatSettings,
    CreateChatRequest,
    ExternalA2ARequest,
    GrantRequest,
    IntegrationAccessRequest,
    IntegrationTokenRequest,
    InternalBotRequest,
    LLMRequest,
    MessageContent,
    NotificationIntegrationRequest,
    NotificationRouteInput,
    NotificationRouteRequest,
    SendMessageRequest,
    UserLookupRequest,
)
from .security import (
    _LOGIN_FAILURES,
    ADMIN_SESSION_COOKIE,
    ADMIN_SESSION_TTL,
    authorized,
    authorized_metrics,
    authorized_notification,
    integration_token,
    notification_token_digest,
)
from .services.bots import bot_record_response
from .services.integrations import notification_token_info
from .services.messages import allows_notification, authorize_run, enqueue_message
from .worker import (
    CredentialSyncWorker,
    JobWorker,
    SingleInstanceJobWorker,
    job_worker,
    recover_jobs_and_work,
    supervise_worker,
)

_level = getattr(logging, str(settings.log_level).upper(), logging.INFO)
if not isinstance(_level, int):
    _level = logging.INFO
logging.basicConfig(
    level=_level,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

__all__ = [
    "ADMIN_SESSION_COOKIE",
    "ADMIN_SESSION_TTL",
    "_LOGIN_FAILURES",
    "AgentRequest",
    "Bot",
    "BotCreateRequest",
    "BotTemplateUpdate",
    "BotTestMessageRequest",
    "BotXCreateRequest",
    "BotXNotifyRequest",
    "BotXSecretKeyRequest",
    "BotXUpdateRequest",
    "ChatMemberRequest",
    "ChatMessageRequest",
    "ChatSettings",
    "CreateChatRequest",
    "CredentialSyncWorker",
    "ExternalA2ARequest",
    "GrantRequest",
    "IntegrationAccessRequest",
    "IntegrationTokenRequest",
    "InternalBotRequest",
    "JobWorker",
    "LLMRequest",
    "MessageContent",
    "NotificationIntegrationRequest",
    "NotificationRouteInput",
    "NotificationRouteRequest",
    "SendMessageRequest",
    "Session",
    "SingleInstanceJobWorker",
    "UserLookupRequest",
    "account_provider",
    "allows_notification",
    "app",
    "authorize_run",
    "authorized",
    "authorized_metrics",
    "authorized_notification",
    "bot",
    "bot_record_response",
    "create_app",
    "create_bot",
    "create_botx",
    "deliver_notification",
    "dispatch_internal_bot_message",
    "dispatch_queued_message",
    "dispatch_template_message",
    "engine",
    "enqueue_message",
    "integration_token",
    "job_worker",
    "legacy_summary",
    "lifespan",
    "list_bot_templates",
    "notification_token_digest",
    "notification_token_info",
    "process_create_chat_job",
    "process_jobs",
    "recover_jobs_and_work",
    "resolve_handler",
    "settings",
    "shutdown",
    "startup",
    "supervise_worker",
    "system_connection",
    "update_bot_template",
]
