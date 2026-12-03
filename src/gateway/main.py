import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import ssl
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi import Path as PathParam
from fastapi.responses import FileResponse, HTMLResponse
from pybotx import (
    BotAccountKey,
    BotAccountWithSecret,
    FastAPIBotAppConfig,
    setup_fastapi_bot,
)
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from .backend import agents, assignments
from .backend.bot import account_provider, bot
from .backend.botx_client import (
    BotXClient,
    BotXClientError,
    BotXConnectionError,
    BotXHTTPError,
    BotXTimeoutError,
)
from .backend.chats import personal_chat_for_user, reconcile_bot_chats_periodically, record_chat
from .backend.config import settings
from .backend.integrations import (
    A2A_SOURCE_PATTERN,
    EXTERNAL_SLUG_PATTERN,
    EchoHandler,
    ExternalAuthType,
    ExternalProtocol,
    ExternalSystem,
    HandlerRequest,
    HttpHandler,
    encode_basic_credentials,
)
from .backend.models import (
    Agent,
    AgentA2ATarget,
    AgentAction,
    AgentConversation,
    AgentEvent,
    AgentLLM,
    AgentPromptRevision,
    AgentTask,
    Bot,
    BotTestChat,
    Chat,
    ExternalA2AAgent,
    InternalBot,
    Job,
    KopatychRun,
    Message,
    NotificationIntegration,
    NotificationRoute,
    NotificationToken,
    UserGrant,
)
from .backend.test_chat import save_reply

# Импорт gateway.bots запускает gateway.bots.__init__ и регистрирует все шаблоны
# ботов из src/gateway/bots/ (echo, example, kopatych).
from .bots.base import BaseBot, command_backend_id, get_template, message_command, template_catalog

_level = getattr(logging, str(settings.log_level).upper(), logging.INFO)
if not isinstance(_level, int):
    _level = logging.INFO
logging.basicConfig(
    level=_level,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("gateway")

engine = create_async_engine(settings.database_url, pool_pre_ping=True)
Session = async_sessionmaker(engine, expire_on_commit=False)


async def startup():
    if not settings.botx_verify_tls:
        logger.warning(
            "BotX TLS certificate verification is disabled; "
            "set GATEWAY_BOTX_VERIFY_TLS=true when CTS endpoints "
            "present trusted certificates"
        )
    if settings.skip_external_tls_verification:
        logger.warning("TLS verification is disabled for REST and A2A by GATEWAY_BOTX_VERIFY_TLS=false")
    if settings.agent_llm_verify_tls is False:
        logger.warning("TLS verification is disabled for LLM by GATEWAY_AGENT_LLM_VERIFY_TLS=false")
    async with Session() as session:
        for item in json.loads(settings.bot_accounts_json):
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
                    id=record.id, botx_id=record.id, name=record.name,
                    template_id=record.template_id, default_handler=record.default_handler,
                ))
            elif not record.cts_url or not record.secret_key:
                record.cts_url = item.get("cts_url")
                record.secret_key = item.get("secret_key")
                record.name = item.get("name", record.name)
                record.enabled = item.get("enabled", record.enabled)
                record.default_handler = item.get("default_handler", record.default_handler)
        await session.commit()
        configured_bots = (await session.scalars(
            select(Bot).where(Bot.enabled.is_(True), Bot.cts_url.is_not(None), Bot.secret_key.is_not(None))
        )).all()
        accounts = []
        for record in configured_bots:
            account_key = BotAccountKey(
                server_id=BotAccountWithSecret(
                    id=record.id,
                    cts_url=record.cts_url,
                    secret_key=record.secret_key,
                ).host.casefold(),
                bot_id=record.id,
            )
            accounts.append(BotAccountWithSecret(
                id=record.id,
                cts_url=record.cts_url,
                secret_key=record.secret_key,
                account_key=account_key,
                revision=record.credential_revision,
            ))
        account_provider.replace_all(accounts)
    app.state.worker = asyncio.create_task(job_worker(bot))


async def shutdown():
    worker = getattr(app.state, "worker", None)
    if worker:
        worker.cancel()
        try: await worker
        except asyncio.CancelledError: pass
    await engine.dispose()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await startup()
    try:
        yield
    finally:
        await shutdown()


app = FastAPI(title="eXpress Bot Gateway", lifespan=lifespan)
setup_fastapi_bot(app, bot=bot, config=FastAPIBotAppConfig(metrics_path=None))


def resolve_handler(name: str):
    configs = json.loads(settings.handler_configs_json)
    config = configs.get(name, {})
    if config.get("type") == "http":
        return HttpHandler(config["url"], config.get("token", ""), config.get("timeout", 20))
    return EchoHandler()


async def legacy_summary(bot_id: uuid.UUID, chat_id: uuid.UUID, payload: dict) -> str:
    """Compatibility path for /summary when the selected template does not override it."""
    if not payload.get("is_group"):
        return "Команда /summary доступна только в группе."
    args = payload["text"].split()
    span = timedelta(days=7) if len(args) > 1 and args[1].lower() == "7d" else timedelta(hours=24)
    since = datetime.now(UTC) - span
    async with Session() as history_session:
        chat_record = await history_session.scalar(
            select(Chat).where(Chat.bot_id == bot_id, Chat.chat_id == chat_id)
        )
        if not chat_record:
            return "Хранение истории для этого чата выключено."
        messages = (await history_session.scalars(
            select(Message).where(
                Message.bot_id == bot_id,
                Message.chat_id == chat_id,
                Message.created_at >= since,
                Message.direction == "incoming",
            ).order_by(Message.created_at)
        )).all()
        if not messages:
            return "За выбранный период история отсутствует."
        handler = resolve_handler(chat_record.handler_name or "summary")
        chunks, chunk = [], ""
        for row in messages:
            line = f"{row.sender_name or row.sender_id}: {row.body}\n"
            if len(chunk) + len(line) > 5000 and chunk:
                chunks.append(chunk)
                chunk = ""
            chunk += line
        if chunk:
            chunks.append(chunk)
        summaries = []
        for index, part in enumerate(chunks):
            result = await handler.handle(HandlerRequest(
                str(bot_id), str(chat_id), "group", payload["sender_id"],
                payload["message_id"], "Составь краткое содержание переписки.",
                command="/summary", context=[{"part": index + 1, "text": part}],
            ))
            if result.status != "completed" or result.error:
                raise RuntimeError(result.error or "summary handler failed")
            if result.text:
                summaries.append(result.text)
        return "\n".join(summaries) or "Не удалось сформировать саммари."


async def dispatch_template_message(bot_record: InternalBot | Bot, request: HandlerRequest) -> str:
    registration = get_template(bot_record.template_id)
    if registration is None:
        return f"Шаблон бота «{bot_record.template_id}» недоступен. Выберите доступный шаблон в админке."

    template_class = registration.bot_class
    command_name = request.command.lower() if request.command else None
    command_info = template_class.command_info(template_class.command_name(request))
    if (template_class.legacy_summary and command_name == "/summary"
            and command_info is None):
        if isinstance(bot_record, InternalBot) and not bot_record.groups_enabled:
            return "Хранение истории групп для этого бота выключено."
        payload = {
            "text": request.text,
            "sender_id": request.user_id,
            "message_id": request.message_id,
            "is_group": request.chat_type == "group",
        }
        return await legacy_summary(uuid.UUID(request.bot_id), uuid.UUID(request.chat_id), payload)

    if (
        registration.id == "echo"
        and bot_record.default_handler not in ("", "echo")
        and (request.chat_type != "group" or request.metadata.get("is_mentioned") or request.metadata.get("is_reply_to_bot") or command_name)
        and command_info is None
    ):
        result = await resolve_handler(bot_record.default_handler).handle(request)
    else:
        if command_info and command_info.external_system:
            async with Session() as session:
                system = await session.scalar(select(NotificationIntegration).where(
                    NotificationIntegration.slug == command_info.external_system,
                ))
                connection = system_connection(system)
            request = replace(request, external_system=connection)
        elif isinstance(bot_record, InternalBot) and bot_record.external_system_id is not None:
            async with Session() as session:
                system = await session.get(NotificationIntegration, bot_record.external_system_id)
                if system and system.outbound_url:
                    request = replace(request, external_system=system_connection(system))
        result = await template_class().dispatch(request)
    if result.status != "completed" or result.error:
        raise RuntimeError(result.error or "bot template handler failed")
    return result.text or ""


async def dispatch_internal_bot_message(bot_record: InternalBot, request: HandlerRequest) -> str:
    command_name = request.command or message_command(request.text)
    if command_name:
        backend = get_template(bot_record.template_id)
        if not backend or not (
            backend.bot_class.has_command(command_name)
            or (command_name == "/summary" and backend.bot_class.legacy_summary)
        ):
            return ""
        return await dispatch_template_message(bot_record, replace(request, command=command_name))
    if request.chat_type == "group" and not (
        request.metadata.get("is_mentioned") or request.metadata.get("is_reply_to_bot")
    ):
        return ""
    # Обычный текст обрабатывает шаблон бота: BaseBot.on_message направляет его
    # назначенному агенту, подклассы могут определить своё поведение.
    backend = get_template(bot_record.template_id)
    handler_class = backend.bot_class if backend else BaseBot
    result = await handler_class().dispatch(request)
    return result.text or ""


def system_connection(system: NotificationIntegration | None) -> ExternalSystem | None:
    if system is None or not system.outbound_url:
        return None
    return ExternalSystem(
        system.id, system.name, system.outbound_url, system.outbound_auth_type,
        system.outbound_token, system.slug, system.protocol, verify_tls=system.verify_tls, source=system.a2a_source,
    )


async def dispatch_queued_message(
    bot_record: InternalBot,
    bot_id: uuid.UUID,
    chat_id: uuid.UUID,
    payload: dict,
) -> str:
    command_name = payload.get("command") or (
        "/summary" if payload.get("kind") == "summary" else None
    )
    request = HandlerRequest(
        bot_id=str(bot_id),
        chat_id=str(chat_id),
        chat_type="group" if payload.get("is_group") else "personal",
        user_id=payload["sender_id"],
        message_id=payload["message_id"],
        text=payload["text"],
        command=command_name,
        metadata={"is_mentioned": payload.get("is_mentioned", False),
                  "is_reply_to_bot": payload.get("is_reply_to_bot", False),
                  "test_chat": payload.get("kind") == "test_message",
                  "reply": payload.get("reply"),
                  "sender_name": payload.get("sender_name"),
                  "sender_timezone": payload.get("sender_timezone"),
                  "sender_ad_login": payload.get("sender_ad_login"),
                  "sender_ad_domain": payload.get("sender_ad_domain"),
                  # Сохранённые данные чата: для созданных через API чатов —
                  # полный запрос создания (create_request/create_members).
                  "chat_settings": payload.get("chat_settings")},
        internal_bot_id=str(bot_record.id),
    )
    return await dispatch_internal_bot_message(bot_record, request)


async def supervise_worker(bot_client):
    """Restart the background loops after an unexpected crash instead of dying silently."""
    while True:
        try:
            await recover_jobs_and_work(bot_client)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background worker crashed; restarting")
            await asyncio.sleep(max(settings.worker_poll_seconds * 5, 5))


async def job_worker(bot_client):
    # Only one release may own the worker during blue-green overlap. Keep the
    # advisory lock on a dedicated connection until the worker is cancelled.
    if engine.dialect.name == "postgresql":
        async with engine.connect() as connection:
            while not await connection.scalar(text("SELECT pg_try_advisory_lock(73412019)")):
                await asyncio.sleep(settings.worker_poll_seconds)
            try:
                await supervise_worker(bot_client)
            finally:
                await connection.execute(text("SELECT pg_advisory_unlock(73412019)"))
    else:
        await supervise_worker(bot_client)


async def recover_jobs_and_work(bot_client):
    async with Session.begin() as session:
        # Jobs that were mid-flight restart immediately: their retry delay
        # belonged to the previous process.
        await session.execute(text(
            "UPDATE jobs SET status='pending', retry_at=NULL WHERE status='processing'"
        ))
    async with asyncio.TaskGroup() as workers:
        workers.create_task(process_jobs(bot_client))
        workers.create_task(assignments.poll_portal_runs(Session, bot_client))
        workers.create_task(reconcile_bot_chats_periodically(Session))
        workers.create_task(agents.run_agent_worker(Session, bot_client))


async def deliver_notification(
    bot_id: uuid.UUID, chat_id: uuid.UUID, text: str, cts_url: str, secret_key: str,
) -> None:
    """Send a notification straight to CTS through the gateway's own BotX client."""
    async with BotXClient(bot_id=bot_id, cts_url=cts_url, secret_key=secret_key) as client:
        await client.send_notification(chat_id, text)


async def process_create_chat_job(session_factory, payload: dict) -> tuple[uuid.UUID, list[dict]]:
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
    members: list[dict] = []
    async with BotXClient(bot_id=bot_id, cts_url=bot.cts_url, secret_key=bot.secret_key) as client:
        for user in request["users"]:
            resolved = await client.find_user_by_email(user["mail"])
            if resolved is None:
                raise ValueError(f"User {user['mail']} was not found on this eXpress server")
            members.append({"mail": user["mail"], "user_huid": str(botx_user_huid(resolved)), "role": user["role"]})
        chat_id = await client.create_chat(
            request["chat_name"], "group_chat", [uuid.UUID(member["user_huid"]) for member in members],
        )
        admins = [uuid.UUID(member["user_huid"]) for member in members if member["role"] == "admin"]
        if admins:
            await client.add_chat_admins(chat_id, admins)
    async with session_factory.begin() as session:
        chat = await record_chat(session, bot_id, chat_id, "group")
        chat.settings = {
            **chat.settings,
            "create_request": request,
            "create_members": members,
        }
    return chat_id, members


def _botx_unavailable(exc: Exception) -> bool:
    """Доступность CTS: таймауты, обрывы связи и серверные ошибки — лечится повтором."""
    if isinstance(exc, (BotXConnectionError, BotXTimeoutError, TimeoutError)):
        return True
    return isinstance(exc, BotXHTTPError) and exc.status_code >= 500


async def process_jobs(bot_client):
    while True:
        async with Session() as session:
            async with session.begin():
                job = await session.scalar(select(Job).where(
                    Job.status == "pending",
                    or_(Job.retry_at.is_(None), Job.retry_at <= datetime.now(UTC)),
                ).order_by(Job.id).with_for_update(skip_locked=True).limit(1))
                if job:
                    job.status = "processing"
                    job.attempts += 1
                    job_id, bot_id, chat_id, payload = job.id, job.bot_id, job.chat_id, job.payload
                    attempts = job.attempts
            if job is None:
                await asyncio.sleep(settings.worker_poll_seconds)
                continue

            delivered_message_id = None
            created_chat_id = None
            created_members = None
            kind = payload.get("kind")
            user_huid = payload.get("user_huid") if kind == "notification" else None
            reply_to_log = None
            test_reply = None
            retry_at = None
            try:
                if kind == "test_message":
                    async with session.begin():
                        test_chat = await session.get(BotTestChat, chat_id)
                        internal_bot = (
                            await session.get(InternalBot, test_chat.internal_bot_id) if test_chat else None
                        )
                    if internal_bot is not None:
                        test_reply = await dispatch_queued_message(internal_bot, bot_id, chat_id, payload)
                    output = ""
                elif kind == "assignment_event":
                    delivered_message_id = await assignments.deliver_assignment_event(Session, bot_client, payload)
                    output = ""
                elif kind == "create_chat":
                    created_chat_id, created_members = await process_create_chat_job(Session, payload)
                    output = ""
                elif kind in {"summary", "message"}:
                    async with session.begin():
                        internal_bot = await session.scalar(
                            select(InternalBot).where(InternalBot.botx_id == bot_id)
                        )
                    if (
                        internal_bot is None
                        or (payload.get("internal_bot_id")
                            and payload["internal_bot_id"] != str(internal_bot.id))
                        or (payload.get("is_group") and not internal_bot.groups_enabled)
                    ):
                        output = ""
                    else:
                        output = await dispatch_queued_message(internal_bot, bot_id, chat_id, payload)
                else:
                    output = payload["text"]
                if output:
                    if kind == "notification":
                        async with session.begin():
                            bot_record = await session.get(Bot, bot_id)
                            if not bot_record or not bot_record.enabled or not bot_record.cts_url or not bot_record.secret_key:
                                raise ValueError("Notification BotX is unavailable")
                            if user_huid:
                                chat_id = await personal_chat_for_user(session, bot_record, uuid.UUID(user_huid))
                                job.chat_id = chat_id
                        await asyncio.wait_for(
                            deliver_notification(
                                bot_id, chat_id, output, bot_record.cts_url, bot_record.secret_key,
                            ),
                            timeout=30,
                        )
                    else:
                        reply_to_log = output
                        reply_id = await asyncio.wait_for(
                            bot_client.send_message(bot_id=bot_id, chat_id=chat_id, body=output),
                            timeout=20,
                        )
            except Exception as exc:  # noqa: BLE001 - any failure must be recorded, not crash the loop
                if _botx_unavailable(exc):
                    # Доступность BotX: повторяем с нарастающей паузой, пока CTS
                    # не ответит; задание не теряется.
                    status = "pending"
                    delivery_error = "botx_unavailable"
                    retry_at = datetime.now(UTC) + timedelta(
                        seconds=min(15 * 2 ** max(attempts - 1, 0), 300),
                    )
                elif isinstance(exc, BotXHTTPError) and exc.status_code in {401, 403}:
                    # Авторизация отклонена CTS: повторы бессмысленны.
                    status = "failed"
                    delivery_error = "botx_unauthorized" if exc.status_code == 401 else "botx_forbidden"
                else:
                    status = "pending" if attempts < 3 else "failed"
                    delivery_error = "timeout" if isinstance(exc, TimeoutError) else "send_failed"
                if user_huid and isinstance(exc, BotXHTTPError) and exc.status_code == 404:
                    delivery_error = "chat_not_found"
                logger.warning(
                    "Job %s delivery failed (attempt %d): %r", job_id, attempts, exc
                )
            else:
                status = "completed"
                delivery_error = None
                logger.info("Job %s delivered to chat %s", job_id, chat_id)

            if status == "failed":
                logger.error("Job %s failed permanently after %d attempts", job_id, attempts)

            async with session.begin():
                record = await session.get(Job, job_id)
                if record:
                    if kind == "test_message":
                        if status == "failed":
                            test_reply = "Не удалось обработать сообщение. Подробности в журнале шлюза."
                        if test_reply:
                            await save_reply(session, chat_id, test_reply, delivery_key=f"job:{job_id}")
                    if delivered_message_id is not None:
                        await assignments.record_assignment_delivery(session, payload, delivered_message_id)
                    if kind == "message" and status == "failed":
                        await assignments.mark_admission_failed(session, bot_id, payload.get("message_id"))
                    if delivery_error == "chat_not_found":
                        await session.execute(update(Chat).where(
                            Chat.bot_id == bot_id, Chat.chat_id == chat_id,
                            Chat.user_huid == uuid.UUID(user_huid),
                        ).values(available=False))
                    record.status = status
                    record.retry_at = retry_at
                    if kind == "create_chat":
                        if created_chat_id is not None:
                            record.chat_id = created_chat_id
                        record.payload = {
                            **payload,
                            **({"chat_id": str(created_chat_id), "members": created_members}
                               if created_chat_id is not None else {}),
                            **({"delivery_error": delivery_error} if delivery_error else {}),
                            **({"delivered_at": datetime.now(UTC).isoformat()} if status == "completed" else {}),
                        }
                    elif kind in {"notification", "assignment_event"}:
                        record.payload = {
                            **payload, "delivery_error": delivery_error,
                            **({"delivered_at": datetime.now(UTC).isoformat()} if status == "completed" else {}),
                            **({"delivered_message_id": str(delivered_message_id)} if delivered_message_id is not None else {}),
                        }
                    elif payload.get("retain_content") is False and status in {"completed", "failed"}:
                        record.payload = {k: v for k, v in payload.items() if k not in {
                            "text", "reply", "sender_name", "sender_timezone", "sender_ad_login", "sender_ad_domain",
                        }}
                    if reply_to_log is not None:
                        record.payload = {
                            **record.payload, "bot_reply": True, "delivery_error": delivery_error,
                            **({"delivery_text": reply_to_log} if payload.get("retain_content") is not False else {}),
                            **({"delivered_at": datetime.now(UTC).isoformat(),
                                "delivered_message_id": str(reply_id)} if status == "completed" else {}),
                        }


ADMIN_SESSION_COOKIE = "gateway_admin_session"
ADMIN_SESSION_TTL = 12 * 60 * 60
ADMIN_STATIC_DIR = Path(__file__).parent / "frontend"


def _constant_time_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _session_signature(timestamp: str) -> str:
    return hmac.new(settings.admin_token.encode(), timestamp.encode(), "sha256").hexdigest()


def _valid_admin_session(value: str | None) -> bool:
    if not value or not settings.admin_token:
        return False
    try:
        timestamp, signature = value.split(".", 1)
        issued_at = int(timestamp)
    except (ValueError, TypeError):
        return False
    now = int(time.time())
    if issued_at > now + 60 or now - issued_at > ADMIN_SESSION_TTL:
        return False
    return _constant_time_equal(signature, _session_signature(timestamp))


async def authorized(
    request: Request,
    x_admin_token: str | None = Header(default=None),
):
    token_ok = bool(settings.admin_token) and bool(x_admin_token) and _constant_time_equal(
        x_admin_token, settings.admin_token
    )
    session_ok = _valid_admin_session(request.cookies.get(ADMIN_SESSION_COOKIE))
    if not (token_ok or session_ok):
        raise HTTPException(401, "Invalid admin token")


class AdminLogin(BaseModel):
    token: str


@app.post("/api/v1/admin/login")
async def admin_login(credentials: AdminLogin, request: Request, response: Response):
    if not settings.admin_token or not _constant_time_equal(credentials.token, settings.admin_token):
        raise HTTPException(401, "Invalid admin token")

    timestamp = str(int(time.time()))
    response.set_cookie(
        ADMIN_SESSION_COOKIE,
        f"{timestamp}.{_session_signature(timestamp)}",
        max_age=ADMIN_SESSION_TTL,
        httponly=True,
        secure=settings.admin_cookie_secure,
        samesite="strict",
        path="/",
    )
    return {"authenticated": True}


@app.get("/api/v1/admin/session")
async def admin_session(request: Request):
    if not _valid_admin_session(request.cookies.get(ADMIN_SESSION_COOKIE)):
        raise HTTPException(401, "Admin session required")
    return {"authenticated": True}


@app.post("/api/v1/admin/logout", status_code=204)
async def admin_logout(response: Response):
    response.delete_cookie(ADMIN_SESSION_COOKIE, path="/", httponly=True, samesite="strict")
    response.status_code = 204
    return response


@app.get("/health/")
async def health(): return {"status": "ok"}


@app.get("/health/ready")
async def ready():
    async with engine.connect() as conn: await conn.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
async def admin_ui():
    return FileResponse(
        ADMIN_STATIC_DIR / "admin.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/static/admin.css")
async def admin_css():
    return FileResponse(
        ADMIN_STATIC_DIR / "admin.css",
        media_type="text/css",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/static/admin.js")
async def admin_js():
    return FileResponse(
        ADMIN_STATIC_DIR / "admin.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/v1/admin/bot-templates", dependencies=[Depends(authorized)])
async def list_bot_templates():
    return template_catalog()


@app.get("/api/v1/admin/bots", dependencies=[Depends(authorized)])
async def list_bots():
    async with Session() as s:
        rows = (await s.scalars(select(Bot))).all()
        return [bot_record_response(b) for b in rows]


@app.get("/api/v1/admin/botx", dependencies=[Depends(authorized)])
async def list_botx():
    async with Session() as session:
        rows = await session.execute(
            select(Bot, InternalBot).outerjoin(InternalBot, InternalBot.botx_id == Bot.id)
            .order_by(Bot.name, Bot.id)
        )
        return [{
            **bot_record_response(record),
            "internal_bot_id": linked.id if linked else None,
            "internal_bot_name": linked.name if linked else None,
        } for record, linked in rows]


@app.post("/api/v1/admin/botx/{bot_id}/check", dependencies=[Depends(authorized)])
async def check_botx(bot_id: uuid.UUID):
    async with Session() as session:
        record = await session.get(Bot, bot_id)
        if record is None:
            raise HTTPException(404, "Подключение BotX не найдено.")
        if not record.enabled or not record.cts_url or not record.secret_key:
            raise HTTPException(409, "Подключение отключено или не настроено.")
        cts_url, secret_key = record.cts_url, record.secret_key

    try:
        async with BotXClient(
            bot_id=bot_id, cts_url=cts_url, secret_key=secret_key
        ) as client:
            chats = await client.list_chats()
    except TimeoutError as exc:
        raise HTTPException(504, "CTS не ответил за время проверки.") from exc
    except BotXConnectionError as exc:
        raise HTTPException(502, "Не удалось связаться с CTS. Проверьте адрес и сетевой доступ.") from exc
    except BotXHTTPError as exc:
        if exc.status_code == 401:
            raise HTTPException(502, "Не удалось авторизовать бота в CTS. Сверьте его учётные данные.") from exc
        if exc.status_code == 403:
            raise HTTPException(502, "CTS запретил боту запрашивать список чатов.") from exc
        if exc.status_code == 429:
            raise HTTPException(503, "CTS ограничил частоту запросов. Повторите проверку позже.") from exc
        raise HTTPException(502, "CTS вернул ошибку при запросе списка чатов.") from exc
    except BotXClientError as exc:
        raise HTTPException(502, "CTS вернул ошибку при запросе списка чатов.") from exc
    return {"status": "ok", "chat_count": len(chats)}


def bot_record_response(record: Bot) -> dict:
    return {
        "bot_id": str(record.id),
        "name": record.name,
        "cts_url": record.cts_url,
        "enabled": record.enabled,
        "notification_ready": bool(record.enabled and record.cts_url and record.secret_key),
        "default_handler": record.default_handler,
        "template_id": record.template_id,
        "template_status": "available" if get_template(record.template_id) else "unavailable",
    }


class BotXCreateRequest(BaseModel):
    bot_id: uuid.UUID
    cts_url: AnyHttpUrl
    secret_key: str = Field(min_length=1, max_length=4096)
    name: str = Field(min_length=1, max_length=200)


class BotCreateRequest(BotXCreateRequest):
    template_id: str = Field(default="echo", min_length=1, max_length=64)


@app.post("/api/v1/admin/bots", dependencies=[Depends(authorized)], status_code=201)
async def create_bot(req: BotCreateRequest):
    return await register_botx(req, req.template_id)


@app.post("/api/v1/admin/botx", dependencies=[Depends(authorized)], status_code=201)
async def create_botx(req: BotXCreateRequest):
    return await register_botx(req, None)


async def register_botx(req: BotXCreateRequest, template_id: str | None):
    if (not req.name.strip() or not req.secret_key.strip()
        or "\x00" in req.name or "\x00" in req.secret_key):
        raise HTTPException(422, "Bot name and secret key are required")
    if template_id is not None and get_template(template_id) is None:
        raise HTTPException(422, "Unknown bot template")

    async with Session() as session:
        record = await session.get(Bot, req.bot_id)
        if record and record.cts_url and record.secret_key:
            raise HTTPException(409, "Bot is already registered")
        if record is None:
            record = Bot(
                id=req.bot_id,
                name=req.name.strip(),
                enabled=True,
                default_handler="echo",
                template_id=template_id or "echo",
                cts_url=str(req.cts_url),
                secret_key=req.secret_key,
                credential_revision=1,
            )
            session.add(record)
        else:
            record.name = req.name.strip()
            record.enabled = True
            if template_id is not None:
                record.template_id = template_id
            record.cts_url = str(req.cts_url)
            record.secret_key = req.secret_key
            record.credential_revision += 1
        if template_id is not None:
            await session.flush()
            linked = await session.scalar(select(InternalBot).where(InternalBot.botx_id == record.id))
            if linked:
                linked.template_id = template_id
            else:
                session.add(InternalBot(
                    name=record.name, botx_id=record.id, template_id=template_id,
                    default_handler=record.default_handler,
                ))
        await session.commit()
        await session.refresh(record)

    publish_botx_credentials(record)
    return bot_record_response(record)


def publish_botx_credentials(record: Bot) -> None:
    account = BotAccountWithSecret(
        id=record.id,
        cts_url=record.cts_url,
        secret_key=record.secret_key,
        revision=record.credential_revision,
    )
    account = account.model_copy(update={
        "account_key": BotAccountKey(server_id=account.host.casefold(), bot_id=record.id),
    })
    account_key = account_provider.upsert(account)
    bot.invalidate_account(account_key)


class BotTemplateUpdate(BaseModel):
    template_id: str = Field(min_length=1, max_length=64)


@app.patch("/api/v1/admin/bots/{bot_id}", dependencies=[Depends(authorized)])
async def update_bot_template(bot_id: uuid.UUID, req: BotTemplateUpdate):
    if get_template(req.template_id) is None:
        raise HTTPException(422, "Unknown bot template")
    async with Session() as session:
        record = await session.get(Bot, bot_id)
        if record is None:
            raise HTTPException(404, "Bot not found")
        record.template_id = req.template_id
        linked = await session.scalar(select(InternalBot).where(InternalBot.botx_id == bot_id))
        if linked:
            linked.template_id = req.template_id
        await session.commit()
        await session.refresh(record)
        return bot_record_response(record)


_INTERNAL_BOTS_URL = "/api/v1/admin/internal-bots"
_BOT_TEST_CHATS_URL = _INTERNAL_BOTS_URL + "/{internal_bot_id}/test-chats"


class BotTestMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    reply_to: uuid.UUID | None = None


async def require_test_chat(session, internal_bot_id: uuid.UUID, chat_id: uuid.UUID) -> BotTestChat:
    chat = await session.get(BotTestChat, chat_id)
    if chat is None or chat.internal_bot_id != internal_bot_id:
        raise HTTPException(404, "Тестовый чат не найден.")
    return chat


@app.post(_BOT_TEST_CHATS_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_bot_test_chat(internal_bot_id: uuid.UUID):
    async with Session.begin() as session:
        if await session.get(InternalBot, internal_bot_id) is None:
            raise HTTPException(404, "Внутренний бот не найден.")
        chat = BotTestChat(internal_bot_id=internal_bot_id)
        session.add(chat)
        await session.flush()
        return {"chat_id": chat.id}


@app.get(_BOT_TEST_CHATS_URL + "/{chat_id}", dependencies=[Depends(authorized)])
async def read_bot_test_chat(internal_bot_id: uuid.UUID, chat_id: uuid.UUID):
    async with Session() as session:
        await require_test_chat(session, internal_bot_id, chat_id)
        messages = (await session.scalars(select(Message).where(
            Message.bot_id == internal_bot_id, Message.chat_id == chat_id,
        ).order_by(Message.id.desc()).limit(200))).all()
        queued = await session.scalar(select(Job.id).where(
            Job.chat_id == chat_id, Job.bot_id == internal_bot_id,
            Job.payload["kind"].as_string() == "test_message", Job.status.in_(("pending", "processing")),
        ).limit(1))
        conversation_id = agents.conversation_key(internal_bot_id, chat_id)
        event = await session.scalar(select(AgentEvent).where(
            AgentEvent.conversation_id == conversation_id, AgentEvent.kind != "timer",
        ).order_by(AgentEvent.id.desc()).limit(1))
        delivery = await session.scalar(select(AgentAction.id).where(
            AgentAction.conversation_id == conversation_id, AgentAction.kind == "send_message",
            AgentAction.status.in_(("pending", "processing")),
        ).limit(1))
        return {
            "messages": [
                {"id": item.message_id, "direction": item.direction, "text": item.body,
                 "sender_name": item.sender_name}
                for item in reversed(messages)
            ],
            "pending": bool(queued or delivery or (event and event.status in ("pending", "processing"))),
            "error": event.error if event and event.status == "failed" else None,
        }


@app.post(_BOT_TEST_CHATS_URL + "/{chat_id}/messages", dependencies=[Depends(authorized)], status_code=202)
async def send_bot_test_message(internal_bot_id: uuid.UUID, chat_id: uuid.UUID, req: BotTestMessageRequest):
    body = req.text
    if not body.strip() or "\x00" in body:
        raise HTTPException(422, "Введите сообщение.")
    async with Session.begin() as session:
        await require_test_chat(session, internal_bot_id, chat_id)
        reply = None
        if req.reply_to:
            target = await session.scalar(select(Message).where(
                Message.bot_id == internal_bot_id, Message.chat_id == chat_id,
                Message.message_id == str(req.reply_to), Message.direction == "outgoing",
            ))
            if target is None:
                raise HTTPException(404, "Сообщение для ответа не найдено.")
            reply = {"message_id": target.message_id, "body": target.body, "author_id": target.sender_id}
        message_id = str(uuid.uuid4())
        sender_id = str(chat_id)
        session.add(Message(
            bot_id=internal_bot_id, chat_id=chat_id, message_id=message_id,
            sender_id=sender_id, direction="incoming", body=body,
        ))
        session.add(Job(bot_id=internal_bot_id, chat_id=chat_id, payload={
            "kind": "test_message", "text": body, "sender_id": sender_id, "message_id": message_id,
            "command": message_command(body),
            "reply": reply, "is_reply_to_bot": reply is not None,
        }))
    return {"message_id": message_id}


class InternalBotRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    template_id: str = Field(min_length=1, max_length=64)
    groups_enabled: bool = True
    # Accepted for older API clients; history follows groups_enabled.
    group_history_enabled: bool = True
    botx_id: uuid.UUID | None = None
    external_system_id: int | None = Field(default=None, ge=1, le=2_147_483_647)
    # The agent that thinks for this bot ("brain"); one agent per bot and one bot per agent.
    agent_id: int | None = Field(default=None, ge=1, le=2_147_483_647)


def internal_bot_info(record: InternalBot, agent: Agent | None = None) -> dict:
    return {
        "id": record.id, "name": record.name, "template_id": command_backend_id(record.template_id),
        "botx_id": record.botx_id, "groups_enabled": record.groups_enabled,
        "group_history_enabled": record.groups_enabled,
        "external_system_id": record.external_system_id,
        "agent_id": agent.id if agent else None, "agent_name": agent.name if agent else None,
    }


def update_internal_settings(record: InternalBot, req: InternalBotRequest) -> None:
    name = req.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(422, "Bot name is invalid")
    if get_template(req.template_id) is None and req.template_id != record.template_id:
        raise HTTPException(422, "Unknown bot template")
    record.name = name
    record.template_id = command_backend_id(req.template_id)
    record.groups_enabled = req.groups_enabled
    record.group_history_enabled = req.groups_enabled


async def validate_internal_bot_connection(session, botx_id: uuid.UUID | None, internal_bot_id=None):
    if botx_id is None:
        return
    if not await session.get(Bot, botx_id, with_for_update=True):
        raise HTTPException(404, "BotX connection not found")
    linked = await session.scalar(select(InternalBot.id).where(InternalBot.botx_id == botx_id))
    if linked is not None and linked != internal_bot_id:
        raise HTTPException(409, "BotX already has an incoming handler")


async def update_internal_bot_system(session, record: InternalBot, req: InternalBotRequest):
    if "external_system_id" not in req.model_fields_set:
        return
    if req.external_system_id is not None and not await session.get(NotificationIntegration, req.external_system_id):
        raise HTTPException(404, "Внешняя система не найдена.")
    record.external_system_id = req.external_system_id


async def update_internal_bot_agent(session, record: InternalBot, req: InternalBotRequest):
    """Attach, swap or detach the bot's agent; a swapped-out agent becomes unbound."""
    if "agent_id" not in req.model_fields_set:
        return
    current = await session.scalar(select(Agent).where(Agent.internal_bot_id == record.id))
    if req.agent_id is not None and current is not None and current.id == req.agent_id:
        return
    agent = None
    if req.agent_id is not None:
        agent = await session.get(Agent, req.agent_id, with_for_update=True)
        if agent is None:
            raise HTTPException(404, "Агент не найден.")
        if agent.internal_bot_id is not None:
            raise HTTPException(409, f"Агент «{agent.name}» уже привязан к другому боту.")
    if current is not None:
        current.internal_bot_id = None
        await agents.stale_conversation_timers(session, current.id, None)
    if agent is not None:
        agent.internal_bot_id = record.id


@app.get(_INTERNAL_BOTS_URL, dependencies=[Depends(authorized)])
async def list_internal_bots():
    async with Session() as session:
        rows = await session.execute(
            select(InternalBot, Agent)
            .outerjoin(Agent, Agent.internal_bot_id == InternalBot.id)
            .order_by(InternalBot.name, InternalBot.id)
        )
        return [internal_bot_info(record, agent) for record, agent in rows]


@app.post(_INTERNAL_BOTS_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_internal_bot(req: InternalBotRequest):
    async with Session.begin() as session:
        await validate_internal_bot_connection(session, req.botx_id)
        record = InternalBot(botx_id=req.botx_id)
        update_internal_settings(record, req)
        await update_internal_bot_system(session, record, req)
        session.add(record)
        await session.flush()
        await update_internal_bot_agent(session, record, req)
        await session.flush()
        return internal_bot_info(record, await session.get(Agent, req.agent_id) if req.agent_id else None)


@app.put(_INTERNAL_BOTS_URL + "/{internal_bot_id}", dependencies=[Depends(authorized)])
async def update_internal_bot(internal_bot_id: uuid.UUID, req: InternalBotRequest):
    async with Session.begin() as session:
        change_connection = "botx_id" in req.model_fields_set
        if change_connection:
            await validate_internal_bot_connection(session, req.botx_id, internal_bot_id)
        record = await session.get(InternalBot, internal_bot_id, with_for_update=True)
        if not record:
            raise HTTPException(404, "Internal bot not found")
        update_internal_settings(record, req)
        await update_internal_bot_system(session, record, req)
        if change_connection:
            record.botx_id = req.botx_id
        await update_internal_bot_agent(session, record, req)
        await session.flush()
        agent = await session.scalar(select(Agent).where(Agent.internal_bot_id == record.id))
        return internal_bot_info(record, agent)


@app.delete(_INTERNAL_BOTS_URL + "/{internal_bot_id}", dependencies=[Depends(authorized)], status_code=204)
async def delete_internal_bot(internal_bot_id: uuid.UUID):
    async with Session.begin() as session:
        record = await session.get(InternalBot, internal_bot_id, with_for_update=True)
        if record is None:
            raise HTTPException(404, "Internal bot not found")
        await session.delete(record)
    return Response(status_code=204)


# --------------------------------------------------------------------------------------
# Agents (CLOUDS_TZ.md): prompt management with revision checks, journal, delivery retry
# --------------------------------------------------------------------------------------

_AGENTS_URL = "/api/v1/admin/agents"
AgentPathId = Annotated[int, PathParam(ge=1, le=2_147_483_647)]
A2ATargetId = Annotated[int, Field(ge=1, le=2_147_483_647)]


class AgentRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    # None until the agent is attached to a bot (from here or from the bot's dialog).
    internal_bot_id: uuid.UUID | None = None
    llm_id: int | None = Field(default=None, ge=1, le=2_147_483_647)
    external_system_id: int | None = Field(default=None, ge=1, le=2_147_483_647)
    a2a_target_ids: list[A2ATargetId] | None = Field(default=None, max_length=20)
    prompt: str | None = Field(default=None, min_length=1, max_length=200_000)
    expected_revision: int | None = Field(default=None, ge=1)
    author: str | None = Field(default=None, max_length=100)


def validate_agent_prompt(prompt: str | None) -> str:
    if prompt is None or not prompt.strip() or "\x00" in prompt:
        raise HTTPException(422, "Промпт агента не может быть пустым.")
    return prompt


def agent_author(req: AgentRequest) -> str:
    return (req.author or "").strip()[:100] or "admin"


def agent_info(agent: Agent, internal_bot: InternalBot | None, llm: AgentLLM | None = None, **extra) -> dict:
    return {
        "id": agent.id, "name": agent.name, "internal_bot_id": agent.internal_bot_id,
        "botx_id": internal_bot.botx_id if internal_bot else None,
        "llm_id": agent.llm_id, "llm_name": llm.name if llm else None,
        "llm_connector": llm.connector if llm else None, "llm_model": llm.model if llm else None,
        "external_system_id": agent.external_system_id,
        "prompt_revision": agent.prompt_revision, "updated_by": agent.updated_by,
        "created_at": agent.created_at, "updated_at": agent.updated_at,
        "llm_configured": llm is not None,
        **extra,
    }


async def validate_agent_bot(session, internal_bot_id: uuid.UUID | None, agent_id: int | None = None) -> None:
    if internal_bot_id is None:
        return
    if not await session.get(InternalBot, internal_bot_id):
        raise HTTPException(404, "Внутренний бот не найден.")
    other = await session.scalar(select(Agent.id).where(Agent.internal_bot_id == internal_bot_id))
    if other is not None and other != agent_id:
        raise HTTPException(409, "Этот внутренний бот уже связан с другим агентом.")


async def validate_agent_llm(session, llm_id: int | None) -> None:
    if llm_id is not None and not await session.get(AgentLLM, llm_id):
        raise HTTPException(404, "LLM-подключение не найдено.")


async def validate_agent_system(session, system_id: int | None) -> None:
    if system_id is not None and not await session.get(NotificationIntegration, system_id):
        raise HTTPException(404, "Внешняя система не найдена.")


async def replace_agent_targets(session, agent: Agent, target_ids: list[int] | None):
    if target_ids is None:
        return
    ids = set(target_ids)
    if ids:
        existing = set(await session.scalars(
            select(ExternalA2AAgent.id).where(ExternalA2AAgent.id.in_(ids)).with_for_update(read=True),
        ))
        if ids != existing:
            raise HTTPException(422, "Один из выбранных внешних агентов A2A не найден.")
    agent.a2a_targets_configured = True
    await session.execute(delete(AgentA2ATarget).where(AgentA2ATarget.agent_id == agent.id))
    session.add_all(AgentA2ATarget(agent_id=agent.id, target_id=target_id) for target_id in sorted(ids))


async def agent_target_ids(session, agent: Agent) -> list[int] | None:
    if not agent.a2a_targets_configured:
        return None
    return list(await session.scalars(
        select(AgentA2ATarget.target_id).where(AgentA2ATarget.agent_id == agent.id)
        .order_by(AgentA2ATarget.target_id),
    ))


_AGENTS_QUERY = (
    select(Agent, InternalBot, AgentLLM)
    .outerjoin(InternalBot, InternalBot.id == Agent.internal_bot_id)
    .outerjoin(AgentLLM, AgentLLM.id == Agent.llm_id)
)


@app.get(_AGENTS_URL, dependencies=[Depends(authorized)])
async def list_agents():
    async with Session() as session:
        rows = await session.execute(_AGENTS_QUERY.order_by(Agent.name, Agent.id))
        targets: dict[int, list[int]] = {}
        for agent_id, target_id in await session.execute(
            select(AgentA2ATarget.agent_id, AgentA2ATarget.target_id).order_by(AgentA2ATarget.target_id)
        ):
            targets.setdefault(agent_id, []).append(target_id)
        return [
            agent_info(agent, internal_bot, llm,
                       a2a_target_ids=targets.get(agent.id, []) if agent.a2a_targets_configured else None)
            for agent, internal_bot, llm in rows
        ]


@app.post(_AGENTS_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_agent(req: AgentRequest):
    name = req.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(422, "Название агента не может быть пустым.")
    prompt = validate_agent_prompt(req.prompt)
    async with Session.begin() as session:
        await validate_agent_bot(session, req.internal_bot_id)
        await validate_agent_llm(session, req.llm_id)
        await validate_agent_system(session, req.external_system_id)
        agent = Agent(
            name=name, internal_bot_id=req.internal_bot_id, llm_id=req.llm_id,
            external_system_id=req.external_system_id,
            prompt=prompt, prompt_revision=1, updated_by=agent_author(req),
        )
        session.add(agent)
        await session.flush()
        await replace_agent_targets(session, agent, req.a2a_target_ids)
        session.add(AgentPromptRevision(agent_id=agent.id, revision=1, prompt=prompt, author=agent.updated_by))
        await session.flush()
        await session.refresh(agent)
        return agent_info(
            agent, await session.get(InternalBot, agent.internal_bot_id) if agent.internal_bot_id else None,
            await session.get(AgentLLM, agent.llm_id) if agent.llm_id else None,
            a2a_target_ids=await agent_target_ids(session, agent),
        )


@app.get(_AGENTS_URL + "/{agent_id}", dependencies=[Depends(authorized)])
async def get_agent(agent_id: AgentPathId):
    async with Session() as session:
        row = (await session.execute(_AGENTS_QUERY.where(Agent.id == agent_id))).first()
        if row is None:
            raise HTTPException(404, "Агент не найден.")
        agent, internal_bot, llm = row
        dialogs = select(AgentConversation.conversation_id).where(AgentConversation.agent_id == agent_id)
        open_tasks = await session.scalar(select(func.count()).select_from(AgentTask).where(
            AgentTask.conversation_id.in_(dialogs), AgentTask.status.in_(["pending", "submitted"]),
        ))
        pending_events = await session.scalar(select(func.count()).select_from(AgentEvent).where(
            AgentEvent.conversation_id.in_(dialogs), AgentEvent.status.in_(["pending", "processing"]),
        ))
        conversations = await session.scalar(select(func.count()).select_from(AgentConversation).where(
            AgentConversation.agent_id == agent_id,
        ))
        return agent_info(
            agent, internal_bot, llm, prompt=agent.prompt,
            a2a_target_ids=await agent_target_ids(session, agent),
            open_tasks=open_tasks or 0, pending_events=pending_events or 0, conversations=conversations or 0,
        )


@app.put(_AGENTS_URL + "/{agent_id}", dependencies=[Depends(authorized)])
async def update_agent(agent_id: AgentPathId, req: AgentRequest):
    """Update the agent record; a prompt change requires the revision the editor loaded."""
    name = req.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(422, "Название агента не может быть пустым.")
    changes_prompt = "prompt" in req.model_fields_set
    if changes_prompt:
        if req.expected_revision is None:
            raise HTTPException(422, "Укажите ожидаемую ревизию промпта.")
        validate_agent_prompt(req.prompt)
    async with Session.begin() as session:
        agent = await session.get(Agent, agent_id, with_for_update=True)
        if agent is None:
            raise HTTPException(404, "Агент не найден.")
        await validate_agent_bot(session, req.internal_bot_id, agent_id)
        await validate_agent_llm(session, req.llm_id)
        await validate_agent_system(session, req.external_system_id)
        if changes_prompt:
            if req.expected_revision != agent.prompt_revision:
                raise HTTPException(409, detail={
                    "code": "revision_conflict", "message": "Промпт уже изменён. Загрузите актуальную версию.",
                    "current_revision": agent.prompt_revision, "current_prompt": agent.prompt,
                })
            agent.prompt = req.prompt
            agent.prompt_revision += 1
            agent.updated_by = agent_author(req)
            session.add(AgentPromptRevision(
                agent_id=agent.id, revision=agent.prompt_revision, prompt=req.prompt, author=agent.updated_by,
            ))
        bot_changed = req.internal_bot_id != agent.internal_bot_id
        agent.name, agent.internal_bot_id = name, req.internal_bot_id
        agent.llm_id, agent.external_system_id = req.llm_id, req.external_system_id
        await replace_agent_targets(session, agent, req.a2a_target_ids)
        if bot_changed:
            # Dialogs of the previous bot keep their history, but their timers must not fire
            # into a bot the agent no longer serves.
            await agents.stale_conversation_timers(session, agent_id, req.internal_bot_id)
        await session.flush()
        await session.refresh(agent)  # updated_at is server-generated and expired after the write
        return agent_info(
            agent, await session.get(InternalBot, agent.internal_bot_id) if agent.internal_bot_id else None,
            await session.get(AgentLLM, agent.llm_id) if agent.llm_id else None,
            a2a_target_ids=await agent_target_ids(session, agent),
        )


@app.delete(_AGENTS_URL + "/{agent_id}", dependencies=[Depends(authorized)], status_code=204)
async def delete_agent(agent_id: AgentPathId):
    async with Session.begin() as session:
        agent = await session.get(Agent, agent_id, with_for_update=True)
        if agent is None:
            raise HTTPException(404, "Агент не найден.")
        await session.delete(agent)
    return Response(status_code=204)


@app.get(_AGENTS_URL + "/{agent_id}/journal", dependencies=[Depends(authorized)])
async def agent_journal(agent_id: AgentPathId, before_id: int | None = Query(default=None, ge=1, le=2_147_483_647)):
    async with Session() as session:
        if not await session.get(Agent, agent_id):
            raise HTTPException(404, "Агент не найден.")
        return await agents.agent_journal(session, agent_id, before_id)


@app.get(_AGENTS_URL + "/{agent_id}/tasks", dependencies=[Depends(authorized)])
async def agent_tasks(agent_id: AgentPathId):
    async with Session() as session:
        if not await session.get(Agent, agent_id):
            raise HTTPException(404, "Агент не найден.")
        rows = await session.execute(
            select(AgentTask, AgentConversation.chat_id)
            .join(AgentConversation, AgentConversation.conversation_id == AgentTask.conversation_id)
            .where(AgentConversation.agent_id == agent_id)
            .order_by(AgentTask.id.desc()).limit(50)
        )
        return [{
            "id": task.id, "task_id": task.task_id, "status": task.status, "text": task.text,
            "initiator_huid": task.initiator_huid, "chat_id": str(chat_id),
            "created_at": task.created_at, "delivered_at": task.delivered_at, "finished_at": task.finished_at,
            "result": task.result,
            "a2a_target": agents.target_label(task.a2a_target),
        } for task, chat_id in rows]


@app.post(_AGENTS_URL + "/{agent_id}/actions/{action_id}/retry", dependencies=[Depends(authorized)])
async def retry_agent_action(agent_id: AgentPathId, action_id: AgentPathId):
    async with Session.begin() as session:
        if not await session.get(Agent, agent_id):
            raise HTTPException(404, "Агент не найден.")
        action = await session.scalar(
            select(AgentAction)
            .join(AgentConversation, AgentConversation.conversation_id == AgentAction.conversation_id)
            .where(AgentAction.id == action_id, AgentConversation.agent_id == agent_id)
        )
        if action is None:
            raise HTTPException(404, "Действие не найдено.")
        await agents.retry_action(session, action_id)
    return {"status": "pending"}


@app.post(_AGENTS_URL + "/{agent_id}/events/{event_id}/retry", dependencies=[Depends(authorized)])
async def retry_agent_event(agent_id: AgentPathId, event_id: AgentPathId):
    async with Session.begin() as session:
        if not await session.get(Agent, agent_id):
            raise HTTPException(404, "Агент не найден.")
        event = await session.scalar(
            select(AgentEvent)
            .join(AgentConversation, AgentConversation.conversation_id == AgentEvent.conversation_id)
            .where(AgentEvent.id == event_id, AgentConversation.agent_id == agent_id)
        )
        if event is None:
            raise HTTPException(404, "Событие не найдено.")
        await agents.retry_event(session, event_id)
    return {"status": "pending"}


# --------------------------------------------------------------------------------------
# Model connections (LLM): the portal's chat connectors with their credentials
# --------------------------------------------------------------------------------------

_LLMS_URL = "/api/v1/admin/llms"


class LLMRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    # Existing API clients can still specify a connector and auth profile explicitly.
    connector: Literal["openai_http", "litellm_http"] | None = None
    base_url: str = Field(min_length=1, max_length=500)
    model: str = Field(min_length=1, max_length=255)
    # Absent or empty on update keeps the stored key; clear_api_key removes it.
    api_key: SecretStr | None = Field(default=None, max_length=4096)
    clear_api_key: bool = False
    auth_header_name: str | None = Field(default=None, max_length=128, pattern=r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
    auth_scheme: Literal["raw", "bearer"] | None = None
    verify_tls: bool = True
    ca_bundle: str | None = Field(default=None, max_length=65_536)
    timeout_seconds: int = Field(default=60, ge=1, le=600)

    @field_validator("ca_bundle")
    @classmethod
    def validate_ca_bundle(cls, value: str | None) -> str | None:
        if not value or not value.strip():
            return None
        value = value.strip()
        try:
            ssl.create_default_context(cadata=value)
        except (OSError, ValueError):
            raise ValueError("Укажите корректный набор PEM-сертификатов для LLM.") from None
        return value

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        try:
            parsed = httpx.URL(value)
        except httpx.InvalidURL:
            raise ValueError("Укажите корректный HTTP(S)-адрес LLM.") from None
        if (parsed.scheme not in {"http", "https"} or not parsed.host
                or parsed.query or parsed.fragment or parsed.userinfo):
            raise ValueError("Укажите HTTP(S)-адрес LLM без параметров и учётных данных.")
        return value

    @field_validator("model")
    @classmethod
    def validate_model(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Укажите имя модели.")
        return value.strip()


def llm_info(record: AgentLLM, **extra) -> dict:
    return {
        "id": record.id, "name": record.name, "connector": record.connector,
        "connector_name": agents.LLM_CONNECTORS.get(record.connector, record.connector),
        "base_url": record.base_url, "model": record.model, "has_key": bool(record.api_key),
        "auth_header_name": record.auth_header_name, "auth_scheme": record.auth_scheme,
        "verify_tls": record.verify_tls, "has_ca_bundle": bool(record.ca_bundle),
        "timeout_seconds": record.timeout_seconds,
        "created_at": record.created_at, "updated_at": record.updated_at, **extra,
    }


def validate_llm_name(req: LLMRequest) -> str:
    name = req.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(422, "Название LLM-подключения не может быть пустым.")
    return name


@app.get(_LLMS_URL, dependencies=[Depends(authorized)])
async def list_llms():
    async with Session() as session:
        rows = await session.scalars(select(AgentLLM).order_by(AgentLLM.name, AgentLLM.id))
        used_by: dict[int, list[dict]] = {}
        for llm_id, agent_id, agent_name in await session.execute(
            select(Agent.llm_id, Agent.id, Agent.name).where(Agent.llm_id.isnot(None))
        ):
            used_by.setdefault(llm_id, []).append({"id": agent_id, "name": agent_name})
        return [llm_info(row, agents=used_by.get(row.id, [])) for row in rows]


@app.post(_LLMS_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_llm(req: LLMRequest):
    key = req.api_key.get_secret_value().strip() if req.api_key is not None else ""
    async with Session.begin() as session:
        record = AgentLLM(
            name=validate_llm_name(req), connector=req.connector or "litellm_http",
            base_url=req.base_url, model=req.model,
            api_key=key or None,
            auth_header_name=req.auth_header_name, auth_scheme=req.auth_scheme,
            verify_tls=req.verify_tls, ca_bundle=req.ca_bundle, timeout_seconds=req.timeout_seconds,
        )
        session.add(record)
        await session.flush()
        await session.refresh(record)
        return llm_info(record)


@app.put(_LLMS_URL + "/{llm_id}", dependencies=[Depends(authorized)])
async def update_llm(llm_id: AgentPathId, req: LLMRequest):
    """Edit the connection; the running worker picks the change up on the next pass."""
    async with Session.begin() as session:
        record = await session.get(AgentLLM, llm_id, with_for_update=True)
        if record is None:
            raise HTTPException(404, "LLM-подключение не найдено.")
        record.name, record.base_url, record.model = validate_llm_name(req), req.base_url, req.model
        if req.connector is not None:
            record.connector = req.connector
        if "auth_header_name" in req.model_fields_set:
            record.auth_header_name = req.auth_header_name
        if "auth_scheme" in req.model_fields_set:
            record.auth_scheme = req.auth_scheme
        if "verify_tls" in req.model_fields_set:
            record.verify_tls = req.verify_tls
        if "ca_bundle" in req.model_fields_set:
            record.ca_bundle = req.ca_bundle
        if "timeout_seconds" in req.model_fields_set:
            record.timeout_seconds = req.timeout_seconds
        key = req.api_key.get_secret_value().strip() if req.api_key is not None else ""
        if req.clear_api_key:
            record.api_key = None
        elif key:
            record.api_key = key
        await session.flush()
        await session.refresh(record)
        return llm_info(record)


@app.delete(_LLMS_URL + "/{llm_id}", dependencies=[Depends(authorized)], status_code=204)
async def delete_llm(llm_id: AgentPathId):
    async with Session.begin() as session:
        record = await session.get(AgentLLM, llm_id, with_for_update=True)
        if record is None:
            raise HTTPException(404, "LLM-подключение не найдено.")
        # The FK clears llm_id. The agent needs an explicit new connection before its next pass.
        await session.delete(record)
    return Response(status_code=204)


@app.post(_LLMS_URL + "/{llm_id}/check", dependencies=[Depends(authorized)])
async def check_llm_connection(llm_id: AgentPathId):
    """Send a minimal completion through the runtime adapter; a 429 counts as reachable."""
    async with Session() as session:
        record = await session.get(AgentLLM, llm_id)
        if record is None:
            raise HTTPException(404, "LLM-подключение не найдено.")
    return await agents.check_llm(record)


class BotXBindingRequest(BaseModel):
    internal_bot_id: uuid.UUID | None


class BotXUpdateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    cts_url: AnyHttpUrl | None = None
    secret_key: str | None = Field(default=None, min_length=1, max_length=4096)
    internal_bot_id: uuid.UUID | None = None


class BotXSecretKeyRequest(BaseModel):
    secret_key: str = Field(min_length=1, max_length=4096)


def validate_botx_secret_key(secret_key: str) -> None:
    if not secret_key.strip() or "\x00" in secret_key:
        raise HTTPException(422, "Secret key is invalid")


@app.patch("/api/v1/admin/botx/{botx_id}/secret-key", dependencies=[Depends(authorized)], status_code=204)
async def set_botx_secret_key(botx_id: uuid.UUID, req: BotXSecretKeyRequest):
    validate_botx_secret_key(req.secret_key)
    async with Session.begin() as session:
        connection = await session.get(Bot, botx_id, with_for_update=True)
        if connection is None:
            raise HTTPException(404, "BotX connection not found")
        if connection.secret_key == req.secret_key:
            return
        connection.secret_key = req.secret_key
        connection.credential_revision += 1

    if connection.enabled and connection.cts_url:
        publish_botx_credentials(connection)


@app.delete("/api/v1/admin/botx/{botx_id}", dependencies=[Depends(authorized)], status_code=204)
async def delete_botx(botx_id: uuid.UUID):
    async with Session.begin() as session:
        connection = await session.get(Bot, botx_id, with_for_update=True)
        if connection is None:
            raise HTTPException(404, "BotX connection not found")
        await session.delete(connection)
    return Response(status_code=204)


@app.put("/api/v1/admin/botx/{botx_id}", dependencies=[Depends(authorized)])
async def update_botx(botx_id: uuid.UUID, req: BotXUpdateRequest):
    name = req.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(422, "BotX name is invalid")
    if req.secret_key is not None:
        validate_botx_secret_key(req.secret_key)

    async with Session.begin() as session:
        connection = await session.get(Bot, botx_id, with_for_update=True)
        if not connection:
            raise HTTPException(404, "BotX connection not found")
        if "internal_bot_id" in req.model_fields_set:
            await set_botx_handler(session, botx_id, req.internal_bot_id)
        connection.name = name
        cts_url = str(req.cts_url) if req.cts_url else connection.cts_url
        secret = req.secret_key if req.secret_key is not None else connection.secret_key
        changed = (cts_url, secret) != (connection.cts_url, connection.secret_key)
        if changed:
            connection.cts_url, connection.secret_key = cts_url, secret
            connection.credential_revision += 1

    if changed and connection.enabled and connection.cts_url and connection.secret_key:
        publish_botx_credentials(connection)
    return bot_record_response(connection)


@app.put("/api/v1/admin/botx/{botx_id}/handler", dependencies=[Depends(authorized)])
async def bind_botx_handler(botx_id: uuid.UUID, req: BotXBindingRequest):
    async with Session.begin() as session:
        connection = await session.get(Bot, botx_id, with_for_update=True)
        if not connection:
            raise HTTPException(404, "BotX connection not found")
        await set_botx_handler(session, botx_id, req.internal_bot_id)
    return {"internal_bot_id": req.internal_bot_id}


async def set_botx_handler(session, botx_id: uuid.UUID, internal_bot_id: uuid.UUID | None):
    target = await session.get(InternalBot, internal_bot_id, with_for_update=True) if internal_bot_id else None
    if internal_bot_id and not target:
        raise HTTPException(404, "Internal bot not found")
    if target and target.botx_id and target.botx_id != botx_id:
        raise HTTPException(409, "Internal bot is already linked to another BotX")
    current = await session.scalar(
        select(InternalBot).where(InternalBot.botx_id == botx_id).with_for_update()
    )
    if current and current != target:
        current.botx_id = None
        await session.flush()
    if target:
        target.botx_id = botx_id


class GrantRequest(BaseModel):
    bot_id: uuid.UUID | None = None
    internal_bot_id: uuid.UUID | None = None
    identity_type: Literal["email", "ad", "huid"]
    identity: str = Field(min_length=1, max_length=320)
    ad_domain: str | None = Field(default=None, max_length=255)
    permission: Literal["use"] = "use"


def grant_response(grant: UserGrant) -> dict:
    return {
        "id": grant.id,
        "internal_bot_id": str(grant.internal_bot_id),
        "bot_id": str(grant.internal_bot_id),
        "identity_type": grant.identity_type,
        "identity": grant.identity_value or grant.user_id,
        "ad_domain": grant.ad_domain,
        "user_huid": grant.user_id,
        "permission": grant.permission,
    }


async def resolve_botx_user_by_email(bot_record: Bot, email: str) -> dict | None:
    async with BotXClient(
        bot_id=bot_record.id, cts_url=bot_record.cts_url, secret_key=bot_record.secret_key
    ) as client:
        return await client.find_user_by_email(email)


async def resolve_botx_user_by_ad(bot_record: Bot, ad_login: str, ad_domain: str) -> dict | None:
    async with BotXClient(
        bot_id=bot_record.id, cts_url=bot_record.cts_url, secret_key=bot_record.secret_key
    ) as client:
        return await client.find_user_by_ad(ad_login, ad_domain)


def botx_user_huid(record: dict) -> uuid.UUID:
    try:
        return uuid.UUID(str(record["user_huid"]))
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(502, "eXpress returned a malformed user record") from exc


@app.post("/api/v1/admin/grants", dependencies=[Depends(authorized)])
async def create_grant(req: GrantRequest):
    async with Session() as s:
        if req.internal_bot_id:
            internal_bot = await s.get(InternalBot, req.internal_bot_id)
        elif req.bot_id:
            internal_bot = await s.scalar(select(InternalBot).where(InternalBot.botx_id == req.bot_id))
        else:
            raise HTTPException(422, "Internal bot is required")
        if not internal_bot:
            raise HTTPException(404, "Internal bot not found")

        identity = req.identity.strip()
        if not identity:
            raise HTTPException(422, "Identity is required")
        if req.identity_type == "ad" and not req.ad_domain:
            raise HTTPException(422, "AD domain is required for an AD account")
        if req.identity_type != "ad" and req.ad_domain:
            raise HTTPException(422, "AD domain is only valid for an AD account")

        if req.identity_type == "huid":
            try:
                resolved_huid = str(uuid.UUID(identity))
            except ValueError as exc:
                raise HTTPException(422, "HUID must be a UUID") from exc
            identity_value = resolved_huid
        else:
            bot_record = await s.get(Bot, internal_bot.botx_id) if internal_bot.botx_id else None
            if not bot_record or not bot_record.enabled or not bot_record.cts_url or not bot_record.secret_key:
                raise HTTPException(422, "Link a connected BotX to resolve users by email or AD")
            try:
                if req.identity_type == "email":
                    if "@" not in identity or any(char.isspace() for char in identity):
                        raise HTTPException(422, "Email address is invalid")
                    resolved_user = await resolve_botx_user_by_email(bot_record, identity)
                else:
                    resolved_user = await resolve_botx_user_by_ad(
                        bot_record, identity, req.ad_domain.strip()
                    )
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(502, "Could not resolve user through BotX") from exc
            if resolved_user is None:
                raise HTTPException(404, "User not found on this eXpress server")
            resolved_huid = str(botx_user_huid(resolved_user))
            identity_value = identity

        existing = await s.scalar(select(UserGrant).where(
            UserGrant.internal_bot_id == internal_bot.id,
            UserGrant.user_id == resolved_huid,
            UserGrant.permission == req.permission,
        ))
        if existing:
            return {"status": "granted", "grant": grant_response(existing)}
        grant = UserGrant(
            internal_bot_id=internal_bot.id,
            user_id=resolved_huid,
            identity_type=req.identity_type,
            identity_value=identity_value,
            ad_domain=req.ad_domain.strip() if req.ad_domain else None,
            permission=req.permission,
        )
        s.add(grant)
        await s.commit()
        await s.refresh(grant)
        return {"status": "granted", "grant": grant_response(grant)}


@app.get("/api/v1/admin/grants", dependencies=[Depends(authorized)])
async def list_grants():
    async with Session() as s:
        return [grant_response(g) for g in (await s.scalars(select(UserGrant))).all()]


@app.delete("/api/v1/admin/grants/{grant_id}", dependencies=[Depends(authorized)])
async def delete_grant(grant_id: int):
    async with Session() as s:
        grant = await s.get(UserGrant, grant_id)
        if grant is None: raise HTTPException(404, "Grant not found")
        await s.delete(grant); await s.commit()
    return Response(status_code=204)


class ChatSettings(BaseModel):
    bot_id: uuid.UUID
    chat_id: uuid.UUID
    history_enabled: bool = True
    handler_name: str | None = None


@app.put("/api/v1/admin/chats", dependencies=[Depends(authorized)])
async def update_chat(req: ChatSettings):
    async with Session() as s:
        if not await s.get(Bot, req.bot_id): raise HTTPException(404, "Bot not found")
        row = await s.scalar(select(Chat).where(Chat.bot_id == req.bot_id, Chat.chat_id == req.chat_id))
        if row is None: row = Chat(bot_id=req.bot_id, chat_id=req.chat_id, chat_type="group")
        row.history_enabled, row.handler_name = req.history_enabled, req.handler_name
        s.add(row); await s.commit()
    return {"status": "updated"}


_INTEGRATIONS_URL = "/api/v1/admin/notification-integrations"
NotificationPathId = Annotated[int, PathParam(ge=1, le=2_147_483_647)]
_EXTERNAL_A2A_URL = _INTEGRATIONS_URL + "/{integration_id}/a2a-agents"


class ExternalA2ARequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=1500)
    slug: str = Field(pattern=EXTERNAL_SLUG_PATTERN)

    @field_validator("name", "description", "slug")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Введите название, слаг и описание возможностей.")
        return value.strip()


def external_a2a_info(target: ExternalA2AAgent) -> dict:
    return {
        "id": target.id, "name": target.name, "description": target.description,
        "slug": target.slug, "endpoint": target.endpoint,
    }


async def save_external_a2a_agent(integration_id: int, req: ExternalA2ARequest, target_id: int | None = None):
    async with Session.begin() as session:
        system = await session.get(NotificationIntegration, integration_id, with_for_update=True)
        if system is None:
            raise HTTPException(404, "Внешняя система не найдена.")
        if target_id is None:
            target = ExternalA2AAgent(integration_id=integration_id)
            session.add(target)
        else:
            target = await session.get(ExternalA2AAgent, target_id, with_for_update=True)
            if target is None or target.integration_id != integration_id:
                raise HTTPException(404, "Внешний A2A-агент не найден.")
        if system.protocol != "a2a" or not system.outbound_url:
            raise HTTPException(422, "Агенты A2A наследуют адрес и авторизацию: настройте систему типа A2A.")
        query = select(ExternalA2AAgent.id).where(
            ExternalA2AAgent.integration_id == integration_id,
            ExternalA2AAgent.slug == req.slug,
        )
        if target_id is not None:
            query = query.where(ExternalA2AAgent.id != target_id)
        with session.no_autoflush:
            if await session.scalar(query.limit(1)) is not None:
                raise HTTPException(409, "Этот слаг уже используется другим агентом системы.")
        # The connection is the system's; a legacy own endpoint is dropped on save.
        target.name, target.description, target.slug = req.name, req.description, req.slug
        target.endpoint, target.token, target.a2a_source = None, None, None
        await session.flush()
        return external_a2a_info(target)


@app.post(_EXTERNAL_A2A_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_external_a2a_agent(integration_id: NotificationPathId, req: ExternalA2ARequest):
    return await save_external_a2a_agent(integration_id, req)


@app.put(_EXTERNAL_A2A_URL + "/{target_id}", dependencies=[Depends(authorized)])
async def update_external_a2a_agent(integration_id: NotificationPathId, target_id: NotificationPathId,
                                    req: ExternalA2ARequest):
    return await save_external_a2a_agent(integration_id, req, target_id)


@app.delete(_EXTERNAL_A2A_URL + "/{target_id}", dependencies=[Depends(authorized)], status_code=204)
async def delete_external_a2a_agent(integration_id: NotificationPathId, target_id: NotificationPathId):
    async with Session.begin() as session:
        target = await session.get(ExternalA2AAgent, target_id, with_for_update=True)
        if target is None or target.integration_id != integration_id:
            raise HTTPException(404, "Внешний A2A-агент не найден.")
        await session.delete(target)
    return Response(status_code=204)


class NotificationRouteRequest(BaseModel):
    chat_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)


class NotificationRouteInput(NotificationRouteRequest):
    bot_id: uuid.UUID


class NotificationIntegrationRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    slug: str | None = Field(default=None, pattern=EXTERNAL_SLUG_PATTERN)
    protocol: ExternalProtocol | None = None
    routes: list[NotificationRouteInput] | None = Field(default=None, max_length=100)
    outbound_url: AnyHttpUrl | None = None
    outbound_auth_type: ExternalAuthType = "none"
    outbound_token: SecretStr | None = None
    verify_tls: bool = True
    a2a_source: str | None = Field(default=None, pattern=A2A_SOURCE_PATTERN)
    # Confirms deleting the system's A2A agents when the protocol leaves A2A.
    delete_a2a_agents: bool = False

    @field_validator("outbound_url")
    @classmethod
    def validate_outbound_url(cls, value):
        if value is not None and len(str(value)) > 2048:
            raise ValueError("Длина адреса не должна превышать 2048 символов.")
        if value is not None and (
            value.username is not None or value.password is not None
            or value.fragment is not None
        ):
            raise ValueError("Укажите адрес API без учётных данных и фрагмента.")
        if value is not None and value.port == 0:
            raise ValueError("Укажите порт от 1 до 65535.")
        return value

    @field_validator("name", "description", mode="before")
    @classmethod
    def strip_text(cls, value):
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("Text must not contain null characters")
            return value.strip()
        return value


class IntegrationAccessRequest(BaseModel):
    outbound_auth_type: ExternalAuthType
    outbound_token: SecretStr | None = None


class IntegrationTokenRequest(BaseModel):
    bot_id: uuid.UUID | None = None
    purpose: Literal["notification", "assignment_events", "a2a_results"] = "notification"

    @model_validator(mode="after")
    def validate_scope(self):
        if self.purpose != "notification" and self.bot_id is not None:
            raise ValueError(f"{self.purpose} tokens are scoped to the external system")
        return self


def notification_token_digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def notification_token_info(token: NotificationToken) -> dict:
    return {
        "id": token.id,
        "bot_id": token.bot_id,
        "purpose": token.purpose,
        "prefix": token.prefix,
        "created_at": token.created_at,
        "revoked_at": token.revoked_at,
    }


@app.get(_INTEGRATIONS_URL, dependencies=[Depends(authorized)])
async def list_notification_integrations():
    async with Session() as session:
        rows = await session.execute(
            select(NotificationIntegration, NotificationToken)
            .outerjoin(NotificationToken, NotificationToken.integration_id == NotificationIntegration.id)
            .order_by(NotificationIntegration.id.desc(), NotificationToken.id.desc())
        )
        result = {}
        for row, token in rows:
            integration = result.setdefault(row.id, {
                "id": row.id, "name": row.name, "description": row.description,
                "slug": row.slug, "protocol": row.protocol,
                "created_at": row.created_at, "tokens": [], "routes": [], "a2a_agents": [],
                "outbound_url": row.outbound_url, "outbound_auth_type": row.outbound_auth_type,
                "outbound_token_set": bool(row.outbound_token), "a2a_source": row.a2a_source,
                "verify_tls": row.verify_tls,
            })
            if token:
                integration["tokens"].append(notification_token_info(token))
        routes = await session.execute(
            select(NotificationRoute, Bot).join(Bot).order_by(Bot.name, Bot.id)
        )
        for route, connection in routes:
            if route.integration_id in result:
                result[route.integration_id]["routes"].append({
                    "bot_id": route.bot_id, "bot_name": connection.name, "chat_ids": route.chat_ids,
                })
        targets = await session.scalars(select(ExternalA2AAgent).order_by(ExternalA2AAgent.name, ExternalA2AAgent.id))
        for target in targets:
            if target.integration_id in result:
                result[target.integration_id]["a2a_agents"].append(external_a2a_info(target))
    return list(result.values())


async def issue_notification_token(session, integration_id: int, scope: IntegrationTokenRequest):
    if scope.bot_id is not None:
        route = await session.get(
            NotificationRoute, (integration_id, scope.bot_id),
            with_for_update={"read": True, "key_share": True},
        )
        if route is None:
            raise HTTPException(404, "Notification route not found")
    secret = "ntf_" + secrets.token_urlsafe(32)
    token = NotificationToken(
        integration_id=integration_id, bot_id=scope.bot_id, purpose=scope.purpose,
        digest=notification_token_digest(secret), prefix=secret[:12],
    )
    session.add(token)
    await session.flush()
    return {**notification_token_info(token), "token": secret}


async def replace_notification_routes(session, integration_id: int, inputs: list[NotificationRouteInput]):
    requested = {item.bot_id: item for item in inputs}
    if len(requested) != len(inputs):
        raise HTTPException(422, "Choose each BotX only once")
    if requested:
        known = set(await session.scalars(select(Bot.id).where(Bot.id.in_(requested))))
        if known != requested.keys():
            raise HTTPException(404, "BotX connection not found")

    current = {
        route.bot_id: route for route in await session.scalars(
            select(NotificationRoute).where(NotificationRoute.integration_id == integration_id)
        )
    }
    for bot_id, route in current.items():
        if bot_id not in requested:
            await session.delete(route)
    for bot_id, item in requested.items():
        route = current.get(bot_id)
        if route is None:
            route = NotificationRoute(integration_id=integration_id, bot_id=bot_id)
            session.add(route)
        if bot_id not in current or "chat_ids" in item.model_fields_set:
            route.chat_ids = list(dict.fromkeys(str(chat_id) for chat_id in item.chat_ids))


def validate_outbound_credentials(auth_type: ExternalAuthType, secret: SecretStr | None) -> str | None:
    token = secret.get_secret_value() if secret is not None else None
    if auth_type == "none":
        if token is not None:
            raise HTTPException(422, "Токен не нужен для авторизации без токена.")
        return None
    if token is None or not 1 <= len(token) <= 4096:
        raise HTTPException(422, "Укажите учётные данные для выбранного типа авторизации.")
    if auth_type == "basic":
        try:
            return encode_basic_credentials(token)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    if any(not 33 <= ord(char) <= 126 for char in token):
        raise HTTPException(422, "Токен должен содержать печатные ASCII-символы без пробелов.")
    return token


def update_outbound_settings(row: NotificationIntegration, req: NotificationIntegrationRequest):
    if "outbound_url" in req.model_fields_set:
        row.outbound_url = str(req.outbound_url) if req.outbound_url is not None else None
    auth_type = req.outbound_auth_type if "outbound_auth_type" in req.model_fields_set else row.outbound_auth_type
    token = row.outbound_token
    if "outbound_token" in req.model_fields_set or auth_type != row.outbound_auth_type:
        token = validate_outbound_credentials(auth_type, req.outbound_token)
    elif auth_type == "none":
        token = None
    elif token is None:
        raise HTTPException(422, "Укажите токен для выбранного типа авторизации.")
    row.outbound_auth_type = auth_type
    row.outbound_token = token
    if "verify_tls" in req.model_fields_set:
        row.verify_tls = req.verify_tls
    if "a2a_source" in req.model_fields_set:
        row.a2a_source = req.a2a_source


def validate_a2a_connection(row: NotificationIntegration, *, validate_path: bool = False):
    if row.protocol == "a2a" and row.outbound_url:
        try:
            endpoint = agents.a2a_tasks_url(row.outbound_url, allow_custom_path=True)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if validate_path and endpoint.rstrip("/") != row.outbound_url.rstrip("/"):
            raise HTTPException(422, f"Укажите полный адрес приёма поручений A2A, например {endpoint}.")


async def save_system_connection(session, row: NotificationIntegration, req: NotificationIntegrationRequest):
    previous_protocol = row.protocol
    if req.slug is not None:
        # The slug binds bot commands to the system (external_system="slug"),
        # so changes take effect for the next dispatch. Uniqueness is enforced
        # by the unique index and reported as a 409 below.
        row.slug = req.slug
    if req.protocol is not None:
        row.protocol = req.protocol
    if (row.slug is None) != (row.protocol is None):
        raise HTTPException(422, "Укажите слаг и тип подключения внешней системы.")
    if row.protocol == "a2a" and previous_protocol != "a2a" and (
        row.outbound_auth_type == "none" and "outbound_auth_type" not in req.model_fields_set
    ):
        raise HTTPException(422, "Выберите тип авторизации для подключения A2A.")
    update_outbound_settings(row, req)
    validate_a2a_connection(
        row, validate_path="outbound_url" in req.model_fields_set or previous_protocol != row.protocol,
    )
    if row.id is not None and previous_protocol == "a2a" and row.protocol != "a2a":
        # Agents inherit the system's A2A connection; switching away removes them.
        agents = (await session.scalars(
            select(ExternalA2AAgent).where(ExternalA2AAgent.integration_id == row.id)
        )).all()
        if agents:
            if not req.delete_a2a_agents:
                raise HTTPException(409, "Смена типа удалит внешних агентов A2A. Подтвердите удаление.")
            for target in agents:
                await session.delete(target)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "Этот слаг уже используется другой внешней системой.") from exc


@app.post(_INTEGRATIONS_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_notification_integration(req: NotificationIntegrationRequest):
    async with Session.begin() as session:
        row = NotificationIntegration(name=req.name, description=req.description, outbound_auth_type="none")
        session.add(row)
        await save_system_connection(session, row, req)
        if req.routes:
            await replace_notification_routes(session, row.id, req.routes)
    return {"id": row.id}


@app.put(_INTEGRATIONS_URL + "/{integration_id}", dependencies=[Depends(authorized)])
async def update_notification_integration(integration_id: NotificationPathId, req: NotificationIntegrationRequest):
    async with Session.begin() as session:
        row = await session.get(NotificationIntegration, integration_id, with_for_update=True)
        if not row:
            raise HTTPException(404, "Integration not found")
        row.name, row.description = req.name, req.description
        await save_system_connection(session, row, req)
        if req.routes is not None:
            await replace_notification_routes(session, row.id, req.routes)
    return {"id": row.id}


@app.patch(_INTEGRATIONS_URL + "/{integration_id}/access-token", dependencies=[Depends(authorized)], status_code=204)
async def set_integration_access(integration_id: NotificationPathId, req: IntegrationAccessRequest):
    token = validate_outbound_credentials(req.outbound_auth_type, req.outbound_token)
    async with Session.begin() as session:
        row = await session.get(NotificationIntegration, integration_id, with_for_update=True)
        if row is None:
            raise HTTPException(404, "Внешняя система не найдена.")
        row.outbound_auth_type = req.outbound_auth_type
        row.outbound_token = token
        validate_a2a_connection(row)
    return Response(status_code=204)


@app.delete(_INTEGRATIONS_URL + "/{integration_id}", dependencies=[Depends(authorized)], status_code=204)
async def delete_notification_integration(integration_id: NotificationPathId):
    async with Session.begin() as session:
        row = await session.get(NotificationIntegration, integration_id, with_for_update=True)
        if row is None:
            raise HTTPException(404, "Внешняя система не найдена.")
        await session.delete(row)
    return Response(status_code=204)


@app.post(_INTEGRATIONS_URL + "/{integration_id}/check", dependencies=[Depends(authorized)])
async def check_external_system(integration_id: NotificationPathId):
    async with Session() as session:
        row = await session.get(NotificationIntegration, integration_id)
        if row is None:
            raise HTTPException(404, "Внешняя система не найдена.")
        if not row.outbound_url:
            raise HTTPException(409, "Укажите адрес внешней системы.")
        url = httpx.URL(row.outbound_url)
        host = url.raw_host.decode("ascii").strip("[]")
        port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)

    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5)
        writer.close()
        await writer.wait_closed()
    except TimeoutError as exc:
        raise HTTPException(504, f"Истекло время ожидания подключения к TCP-порту {port}.") from exc
    except OSError as exc:
        raise HTTPException(502, f"Не удалось подключиться к TCP-порту {port}.") from exc
    return {"status": "ok", "port": port}


@app.put(_INTEGRATIONS_URL + "/{integration_id}/routes/{bot_id}", dependencies=[Depends(authorized)])
async def upsert_notification_route(
    integration_id: NotificationPathId, bot_id: uuid.UUID, req: NotificationRouteRequest,
):
    async with Session.begin() as session:
        if not await session.get(NotificationIntegration, integration_id, with_for_update=True):
            raise HTTPException(404, "Integration not found")
        if not await session.get(Bot, bot_id):
            raise HTTPException(404, "BotX connection not found")
        route = await session.get(NotificationRoute, (integration_id, bot_id))
        if not route:
            route = NotificationRoute(integration_id=integration_id, bot_id=bot_id)
            session.add(route)
        route.chat_ids = list(dict.fromkeys(str(chat_id) for chat_id in req.chat_ids))
    return {"bot_id": bot_id, "chat_ids": route.chat_ids}


@app.delete(_INTEGRATIONS_URL + "/{integration_id}/routes/{bot_id}", dependencies=[Depends(authorized)], status_code=204)
async def delete_notification_route(integration_id: NotificationPathId, bot_id: uuid.UUID):
    async with Session.begin() as session:
        if not await session.get(NotificationIntegration, integration_id, with_for_update=True):
            raise HTTPException(404, "Integration not found")
        route = await session.get(NotificationRoute, (integration_id, bot_id))
        if route:
            await session.delete(route)
    return Response(status_code=204)


@app.post(_INTEGRATIONS_URL + "/{integration_id}/tokens", dependencies=[Depends(authorized)], status_code=201)
async def create_notification_token(
    integration_id: NotificationPathId, response: Response, scope: IntegrationTokenRequest | None = None,
):
    async with Session.begin() as session:
        if not await session.get(NotificationIntegration, integration_id, with_for_update=True):
            raise HTTPException(404, "Integration not found")
        token = await issue_notification_token(session, integration_id, scope or IntegrationTokenRequest())
    response.headers["Cache-Control"] = "no-store"
    return token


@app.delete(_INTEGRATIONS_URL + "/{integration_id}/tokens/{token_id}", dependencies=[Depends(authorized)], status_code=204)
async def revoke_notification_token(integration_id: NotificationPathId, token_id: NotificationPathId):
    async with Session.begin() as session:
        token = await session.get(NotificationToken, token_id, with_for_update=True)
        if not token or token.integration_id != integration_id:
            raise HTTPException(404, "Token not found")
        if token.revoked_at is None:
            token.revoked_at = datetime.now(UTC)
    return Response(status_code=204)


@app.get(_INTEGRATIONS_URL + "/{integration_id}/logs", dependencies=[Depends(authorized)])
async def notification_integration_logs(
    integration_id: NotificationPathId,
    before_id: int | None = Query(default=None, ge=1, le=2_147_483_647),
):
    async with Session() as session:
        if not await session.get(NotificationIntegration, integration_id):
            raise HTTPException(404, "Integration not found")
        return await _delivery_logs(
            session, before_id,
            or_(NotificationToken.integration_id == integration_id,
                Job.payload["external_system_id"].as_integer() == integration_id),
        )


@app.get("/api/v1/admin/botx/{bot_id}/logs", dependencies=[Depends(authorized)])
async def botx_delivery_logs(
    bot_id: uuid.UUID,
    before_id: int | None = Query(default=None, ge=1, le=2_147_483_647),
):
    async with Session() as session:
        if not await session.get(Bot, bot_id):
            raise HTTPException(404, "BotX connection not found")
        return await _delivery_logs(session, before_id, Job.bot_id == bot_id)


async def _delivery_logs(session, before_id, scope):
    query = (
        select(Job, NotificationToken.prefix, Bot.name)
        .outerjoin(NotificationToken, Job.notification_token_id == NotificationToken.id)
        .join(Bot, Job.bot_id == Bot.id)
        .where(scope, or_(Job.payload["kind"].as_string().in_(("notification", "assignment_event", "create_chat")),
                          Job.payload["bot_reply"].as_boolean().is_(True)))
        .order_by(Job.id.desc()).limit(51)
    )
    if before_id is not None:
        query = query.where(Job.id < before_id)
    rows = (await session.execute(query)).all()
    entries = [
        {
            "job_id": job.id, "bot_id": job.bot_id, "bot_name": bot_name, "chat_id": job.chat_id,
            "token_prefix": prefix, "created_at": job.created_at, "status": job.status,
            "attempts": job.attempts, "delivery_error": job.payload.get("delivery_error"),
            "kind": job.payload["kind"], "event_kind": job.payload.get("event_kind"),
            "text": job.payload.get("delivery_text") or (
                job.payload.get("text") if job.payload["kind"] == "notification" else None
            ),
            "delivered_at": job.payload.get("delivered_at"),
            "delivered_message_id": job.payload.get("delivered_message_id"),
        }
        for job, prefix, bot_name in rows[:50]
    ]
    return {"entries": entries, "next_before_id": entries[-1]["job_id"] if len(rows) > 50 else None}


async def authorized_notification(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    x_notification_token: str | None = Header(default=None, include_in_schema=False),
    x_admin_token: str | None = Header(default=None),
) -> NotificationToken | None:
    api_key = x_api_key if x_api_key is not None else x_notification_token
    if api_key and settings.notification_token and _constant_time_equal(api_key, settings.notification_token):
        return None
    if api_key and api_key.startswith("ntf_"):
        async with Session() as session:
            token = await integration_token(session, api_key, "notification")
        if token:
            return token
    elif x_api_key is None:
        await authorized(request, x_admin_token)
        return None
    raise HTTPException(401, "Invalid notification API key")


async def integration_token(session, secret: str, purpose: str) -> NotificationToken | None:
    return await session.scalar(select(NotificationToken).where(
        NotificationToken.digest == notification_token_digest(secret),
        NotificationToken.revoked_at.is_(None),
        NotificationToken.purpose == purpose,
    ))


@app.post("/api/v1/integrations/assignments/events", status_code=202)
async def assignment_event(
    event: assignments.AssignmentCallback,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None, include_in_schema=False),
    x_assignment_connector: str | None = Header(default=None),
):
    if x_api_key is None:
        scheme, _, secret = (authorization or "").partition(" ")
        if scheme.casefold() == "bearer":
            x_api_key = secret
    if not x_api_key or not x_api_key.startswith("ntf_") or not x_assignment_connector:
        raise HTTPException(401, "Invalid assignment event credentials")
    async with Session.begin() as session:
        token = await integration_token(session, x_api_key, "assignment_events")
        system = await session.get(NotificationIntegration, token.integration_id) if token is not None else None
        if system is None or system.a2a_source != x_assignment_connector:
            raise HTTPException(401, "Invalid assignment event credentials")
        await assignments.enqueue_assignment_event(session, system.id, event)
    return {"status": "accepted"}


@app.post("/api/v1/a2a/results", status_code=204, deprecated=True, summary="Receive a legacy A2A callback")
async def a2a_result(
    body: agents.A2AResult,
    response: Response,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None),
    x_assignment_connector: str | None = Header(default=None),
):
    """Pochemuchka → Clouds (CONTRACT.md): 204 once stored or for an exact repeat, 404 unknown task, 409 conflict."""
    secret = x_api_key
    if secret is None:
        scheme, _, bearer = (authorization or "").partition(" ")
        secret = bearer if scheme.casefold() == "bearer" else None
    if not secret or not secret.startswith("ntf_"):
        raise HTTPException(401, "Invalid A2A result credentials")
    async with Session.begin() as session:
        token = await integration_token(session, secret, "a2a_results")
        system = await session.get(NotificationIntegration, token.integration_id) if token is not None else None
        if system is None or (
            system.a2a_source and x_assignment_connector is not None and x_assignment_connector != system.a2a_source
        ):
            raise HTTPException(401, "Invalid A2A result credentials")
        await agents.accept_result(session, system.id, body)
    response.headers["Cache-Control"] = "no-store"
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


class MessageContent(BaseModel):
    text: str

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Message text must be non-blank and contain no null characters")
        return value


class SendMessageRequest(MessageContent):
    bot_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    chat_id: uuid.UUID | None = None
    user_huid: uuid.UUID | None = None
    email: str | None = None

    @model_validator(mode="after")
    def validate_recipient(self) -> "SendMessageRequest":
        targets = (self.chat_id, self.run_id, self.user_huid, self.email)
        if sum(target is not None for target in targets) != 1:
            raise ValueError("Specify exactly one of chat_id, run_id, user_huid or email")
        if self.email is not None and (
            "@" not in self.email or any(char.isspace() for char in self.email)
        ):
            raise ValueError("Email address is invalid")
        return self


async def allows_notification(
    session,
    token: NotificationToken,
    bot_id: uuid.UUID,
    chat_id: uuid.UUID | None,
    *,
    user_targeted: bool = False,
):
    if token.bot_id is not None and token.bot_id != bot_id:
        return False
    route = await session.get(NotificationRoute, (token.integration_id, bot_id))
    if not route:
        return False
    if user_targeted:
        # Fail closed: a user-targeted delivery may land in any personal chat,
        # so it is only allowed when the route has no chat allowlist.
        return not route.chat_ids
    return not route.chat_ids or str(chat_id) in route.chat_ids


@app.post("/api/v1/messages", status_code=202)
@app.post("/api/v1/notifications", status_code=202)
async def send_message(
    req: SendMessageRequest,
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    return await enqueue_message(req, token)


async def enqueue_message(req: SendMessageRequest, token: NotificationToken | None):
    """Поставить уведомление в очередь. Доставка — только в личный чат с ботом.

    Адресат всегда пользователь: `chat_id` должен быть известным шлюзу личным
    чатом этого бота, `run_id` адресует автора поручения, `user_huid`/`email` —
    конкретного пользователя.
    """
    async with Session.begin() as session:
        recipient_huid = req.user_huid
        if req.run_id is not None:
            if token is None:
                raise HTTPException(401, "Integration token required")
            run = await authorize_run(session, token, req.run_id)
            if req.bot_id is not None and req.bot_id != run.bot_id:
                raise HTTPException(403, "bot_id does not match the assignment's bot")
            bot_id = run.bot_id
            # Уведомление по поручению уходит его автору в личный чат с ботом.
            try:
                recipient_huid = uuid.UUID(run.sender_id)
            except ValueError as exc:
                raise HTTPException(409, "Assignment has no valid author HUID") from exc
        else:
            bot_id = req.bot_id or (token.bot_id if token else None)
        user_targeted = req.email is not None or recipient_huid is not None
        if bot_id is None:
            raise HTTPException(422, "bot_id is required unless the token is scoped to a BotX route")
        if token and not await allows_notification(
            session, token, bot_id, req.chat_id, user_targeted=user_targeted,
        ):
            raise HTTPException(403, "System is not authorized to send to this BotX and chat")
        record = await session.get(Bot, bot_id)
        if not record or not record.enabled or not record.cts_url or not record.secret_key:
            raise HTTPException(404, "Bot not found or not connected")
        if req.chat_id is not None:
            chat_type = await session.scalar(select(Chat.chat_type).where(
                Chat.bot_id == bot_id, Chat.chat_id == req.chat_id,
            ))
            if chat_type is None:
                raise HTTPException(404, "Chat is not known to this bot")
            if chat_type != "personal":
                raise HTTPException(422, "Notifications are delivered only to personal chats with the bot")
        if req.email is not None:
            try:
                resolved = await resolve_botx_user_by_email(record, req.email)
            except BotXClientError as exc:
                raise HTTPException(502, "Could not resolve user through BotX") from exc
            if resolved is None:
                raise HTTPException(404, "User not found on this eXpress server")
            recipient_huid = botx_user_huid(resolved)
        if recipient_huid is not None:
            try:
                target_chat_id = await personal_chat_for_user(session, record, recipient_huid)
            except BotXClientError as exc:
                raise HTTPException(502, "Could not resolve a personal chat with this user on CTS") from exc
        else:
            target_chat_id = req.chat_id
        payload = {"text": req.text, "kind": "notification"}
        if req.run_id is not None:
            payload["run_id"] = str(req.run_id)
        if recipient_huid is not None:
            payload["user_huid"] = str(recipient_huid)
        job = Job(
            bot_id=bot_id,
            chat_id=target_chat_id,
            payload=payload,
            notification_token_id=token.id if token else None,
        )
        session.add(job)
        await session.flush()
        logger.info(
            "Notification job %s accepted for bot %s chat %s%s",
            job.id, bot_id, target_chat_id,
            f" (user {recipient_huid})" if recipient_huid is not None else "",
        )
    response = {"job_id": job.id, "status": job.status}
    if recipient_huid is not None:
        response["user_huid"] = str(recipient_huid)
        response["chat_id"] = str(target_chat_id)
    return response


class BotXNotifyRequest(MessageContent):
    """Сообщение из модалки «Отправить сообщение» на карточке BotX в админке."""

    email: str = Field(min_length=3, max_length=320)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        value = value.strip()
        if "@" not in value or any(char.isspace() for char in value):
            raise ValueError("Email address is invalid")
        return value


@app.post("/api/v1/admin/botx/{bot_id}/notify", dependencies=[Depends(authorized)], status_code=202)
async def send_botx_message(bot_id: uuid.UUID, req: BotXNotifyRequest):
    """Отправить личное сообщение пользователю через это подключение BotX.

    Идёт общим путём уведомлений: пользователь ищется по почте в каталоге
    eXpress, сообщение ставится в очередь в его личный чат с этим ботом.
    Токен внешней системы не нужен — права проверяет админ-авторизация.
    """
    return await enqueue_message(
        SendMessageRequest(text=req.text, bot_id=bot_id, email=req.email), None,
    )


@app.get("/api/v1/messages/{job_id}")
@app.get("/api/v1/notifications/{job_id}")
async def notification_status(
    job_id: int = PathParam(ge=1, le=2_147_483_647),
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    async with Session() as session:
        job = await session.get(Job, job_id)
        if not job or job.payload.get("kind") not in {"notification", "create_chat"}:
            raise HTTPException(404, "Notification not found")
        if token:
            owner = await session.get(NotificationToken, job.notification_token_id) if job.notification_token_id else None
            if (
                not owner or owner.integration_id != token.integration_id
                or not await allows_notification(
                    session, token, job.bot_id, job.chat_id,
                    user_targeted=job.payload.get("user_huid") is not None,
                )
            ):
                raise HTTPException(404, "Notification not found")
        result = {"job_id": job.id, "status": job.status, "attempts": job.attempts}
        if job.payload.get("kind") == "create_chat":
            # Создание чата: результат появляется после отработки задания.
            result.update({
                "chat_id": job.payload.get("chat_id"),
                "members": job.payload.get("members"),
                "delivery_error": job.payload.get("delivery_error"),
            })
        return result


async def authorize_run(session, token: NotificationToken, run_id: uuid.UUID) -> KopatychRun:
    run = await session.scalar(select(KopatychRun).where(
        KopatychRun.run_id == run_id,
        KopatychRun.external_system_id == token.integration_id,
        KopatychRun.terminal.is_(False),
    ))
    if not run:
        raise HTTPException(404, "Run not found")
    if token.bot_id is not None and token.bot_id != run.bot_id:
        raise HTTPException(403, "Token is not authorized for this bot")
    return run


@app.get(
    "/api/v1/chats/{chat_id}/messages",
    summary="Read messages received from BotX in the assignment's source chat",
)
async def read_chat_messages(
    chat_id: uuid.UUID,
    run_id: uuid.UUID = Query(),  # noqa: B008
    limit: int = Query(default=50, ge=1, le=500),
    token: NotificationToken = Depends(authorized_notification),  # noqa: B008
):
    if token is None:
        raise HTTPException(401, "Integration token required")
    async with Session() as session:
        run = await authorize_run(session, token, run_id)
        if chat_id != run.chat_id:
            raise HTTPException(403, "History is only available for the source chat of the run")
        if not await allows_notification(session, token, run.bot_id, chat_id):
            raise HTTPException(403, "System is not authorized for this BotX chat")
        chat = await session.scalar(select(Chat).where(Chat.bot_id == run.bot_id, Chat.chat_id == chat_id))
        bot = await session.get(Bot, run.bot_id)
        if not chat or not chat.available or not bot or not bot.enabled:
            raise HTTPException(404, "Chat not available for this bot")
        internal_bot = await session.get(InternalBot, run.internal_bot_id)
        if (
            not internal_bot or internal_bot.botx_id != bot.id
            or not (chat.history_enabled if chat.chat_type == "personal" else internal_bot.groups_enabled)
        ):
            raise HTTPException(403, "Chat history is disabled")
        rows = (await session.scalars(select(Message).where(
            Message.bot_id == run.bot_id, Message.chat_id == chat_id,
        ).order_by(Message.created_at.desc(), Message.id.desc()).limit(limit))).all()
        return {"chat_id": str(chat_id), "messages": [
            {"message_id": row.message_id, "sender_id": row.sender_id, "sender_name": row.sender_name,
             "direction": row.direction, "text": row.body, "created_at": row.created_at,
             "message_type": row.message_type} for row in reversed(rows)
        ]}


class ChatMessageRequest(MessageContent):
    model_config = ConfigDict(extra="forbid")

    bot_id: uuid.UUID | None = None
    chat_id: uuid.UUID | None = None


@app.post("/api/v1/chats/{chat_id}/messages", status_code=202)
async def send_chat_message(
    chat_id: uuid.UUID,
    req: ChatMessageRequest,
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    if req.chat_id is not None and req.chat_id != chat_id:
        raise HTTPException(422, "Body chat_id must match the path")
    return await enqueue_message(SendMessageRequest(
        text=req.text, bot_id=req.bot_id, chat_id=chat_id,
    ), token)


class ChatMemberRequest(BaseModel):
    mail: str = Field(min_length=3, max_length=320)
    role: Literal["admin", "user"] = "user"

    @field_validator("mail")
    @classmethod
    def validate_mail(cls, value: str) -> str:
        value = value.strip().casefold()
        if "@" not in value or any(char.isspace() for char in value):
            raise ValueError("Email address is invalid")
        return value


class CreateChatRequest(BaseModel):
    chat_name: str = Field(min_length=1, max_length=200)
    # Accepted for compatibility; must match the token's BotX route when given.
    bot_id: uuid.UUID | None = None
    users: list[ChatMemberRequest] = Field(min_length=1, max_length=100)

    @field_validator("chat_name")
    @classmethod
    def validate_chat_name(cls, value: str) -> str:
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("Chat name is required")
        return value

    @model_validator(mode="after")
    def validate_members(self) -> "CreateChatRequest":
        mails = [user.mail for user in self.users]
        if len(set(mails)) != len(mails):
            raise ValueError("Duplicate emails in the member list")
        return self


@app.post("/api/v1/chats", status_code=202, summary="Queue a group chat creation on the bot's BotX")
async def create_group_chat(
    req: CreateChatRequest,
    token: NotificationToken = Depends(authorized_notification),  # noqa: B008
):
    """Поставить в очередь создание группового чата от имени внутреннего бота.

    Обработка возможна только по ключу внешней системы, привязанному к
    маршруту BotX с внутренним ботом: бот определяется ключом. Весь JSON
    запроса сохраняется в задании, а после создания — в карточке чата, откуда
    бот может читать данные (``metadata["chat_settings"]`` во входящих
    сообщениях). Недоступность BotX не теряет задание: воркер повторяет
    создание с нарастающей паузой, пока CTS не ответит.
    """
    if token is None:
        raise HTTPException(401, "Integration token required")
    if token.bot_id is None:
        raise HTTPException(422, "A route-scoped token is required: it selects the BotX of the internal bot")
    if req.bot_id is not None and req.bot_id != token.bot_id:
        raise HTTPException(403, "bot_id does not match the token's BotX route")
    bot_id = token.bot_id
    async with Session.begin() as session:
        if not await allows_notification(session, token, bot_id, None, user_targeted=True):
            raise HTTPException(403, "System is not authorized to act on this BotX")
        record = await session.get(Bot, bot_id)
        if not record or not record.enabled or not record.cts_url or not record.secret_key:
            raise HTTPException(404, "Bot not found or not connected")
        internal = await session.scalar(select(InternalBot).where(InternalBot.botx_id == bot_id))
        if internal is None:
            raise HTTPException(409, "This BotX connection has no internal bot; chat creation requires one")
        job = Job(
            bot_id=bot_id, chat_id=uuid.uuid4(),
            payload={"kind": "create_chat", "bot_id": str(bot_id), "request": req.model_dump(mode="json")},
            notification_token_id=token.id,
        )
        session.add(job)
        await session.flush()
    return {"job_id": job.id, "status": "pending"}


class UserLookupRequest(BaseModel):
    bot_id: uuid.UUID | None = None
    email: str | None = None
    ad_login: str | None = None
    ad_domain: str | None = None

    @model_validator(mode="after")
    def validate_lookup(self) -> "UserLookupRequest":
        if self.email is not None:
            if not self.email.strip() or "@" not in self.email or any(char.isspace() for char in self.email):
                raise ValueError("Email address is invalid")
            if self.ad_login is not None or self.ad_domain is not None:
                raise ValueError("Specify email or AD login and domain")
        elif not self.ad_login or not self.ad_domain:
            raise ValueError("Specify email or both ad_login and ad_domain")
        return self


@app.post("/api/v1/users/search")
async def search_user(
    req: UserLookupRequest,
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    bot_id = req.bot_id or (token.bot_id if token else None)
    if bot_id is None:
        raise HTTPException(422, "bot_id is required unless the token is scoped to a BotX route")
    async with Session() as session:
        if token and not await allows_notification(session, token, bot_id, None, user_targeted=True):
            raise HTTPException(403, "System is not authorized to search users on this BotX")
        bot = await session.get(Bot, bot_id)
    if not bot or not bot.enabled or not bot.cts_url or not bot.secret_key:
        raise HTTPException(404, "Bot not found or not connected")
    try:
        async with BotXClient(bot_id=bot.id, cts_url=bot.cts_url, secret_key=bot.secret_key) as client:
            if req.email is not None:
                result = await client.find_user_by_email(req.email)
            else:
                result = await client.find_user_by_ad(req.ad_login, req.ad_domain)
    except BotXClientError as exc:
        raise HTTPException(502, "Could not search user through BotX") from exc
    return {"user": result}


@app.get("/metrics", dependencies=[Depends(authorized)])
async def metrics():
    async with Session() as s:
        pending = await s.scalar(
            select(func.count()).select_from(Job).where(Job.status == "pending")
        )
    body = (
        "# HELP gateway_pending_jobs Number of queued jobs waiting for the worker.\n"
        "# TYPE gateway_pending_jobs gauge\n"
        f"gateway_pending_jobs {pending or 0}\n"
    )
    return Response(body, media_type="text/plain; version=0.0.4; charset=utf-8")
