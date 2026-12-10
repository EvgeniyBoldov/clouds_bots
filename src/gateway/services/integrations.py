"""External systems, A2A agents and notification tokens."""
import asyncio
import secrets
import ssl
import time
import uuid

import httpx
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from .. import db
from ..backend import http_clients
from ..backend.a2a import a2a_tasks_url
from ..backend.http_activity import observe_http
from ..backend.integrations import ExternalSystem, encode_basic_credentials
from ..backend.models import (
    Bot,
    ExternalA2AAgent,
    Job,
    NotificationIntegration,
    NotificationRoute,
    NotificationToken,
)
from ..schemas import (
    ExternalA2ARequest,
    IntegrationTokenRequest,
    JournalQuery,
    NotificationIntegrationRequest,
    NotificationRouteInput,
)
from ..security import notification_token_digest


def external_a2a_info(target: ExternalA2AAgent) -> dict:
    return {
        "id": target.id,
        "name": target.name,
        "description": target.description,
        "slug": target.slug,
        "endpoint": target.endpoint,
    }


async def save_external_a2a_agent(
    integration_id: int, req: ExternalA2ARequest, target_id: int | None = None
):
    async with db.Session.begin() as session:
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
            raise HTTPException(
                422, "Агенты A2A наследуют адрес и авторизацию: настройте систему типа A2A."
            )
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


def notification_token_info(token: NotificationToken) -> dict:
    return {
        "id": token.id,
        "bot_id": token.bot_id,
        "purpose": token.purpose,
        "prefix": token.prefix,
        "created_at": token.created_at,
        "revoked_at": token.revoked_at,
    }


async def issue_notification_token(session, integration_id: int, scope: IntegrationTokenRequest):
    if scope.bot_id is not None:
        route = await session.get(
            NotificationRoute,
            (integration_id, scope.bot_id),
            with_for_update={"read": True, "key_share": True},
        )
        if route is None:
            raise HTTPException(404, "Notification route not found")
    secret = "ntf_" + secrets.token_urlsafe(32)
    token = NotificationToken(
        integration_id=integration_id,
        bot_id=scope.bot_id,
        purpose=scope.purpose,
        digest=notification_token_digest(secret),
        prefix=secret[:12],
    )
    session.add(token)
    await session.flush()
    return {**notification_token_info(token), "token": secret}


async def replace_notification_routes(
    session, integration_id: int, inputs: list[NotificationRouteInput]
):
    requested = {item.bot_id: item for item in inputs}
    if len(requested) != len(inputs):
        raise HTTPException(422, "Choose each BotX only once")
    if requested:
        known = set(await session.scalars(select(Bot.id).where(Bot.id.in_(requested))))
        if known != requested.keys():
            raise HTTPException(404, "BotX connection not found")

    current = {
        route.bot_id: route
        for route in await session.scalars(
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


def validate_outbound_credentials(
    auth_type, secret: SecretStr | None
) -> str | None:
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
    auth_type = (
        req.outbound_auth_type
        if "outbound_auth_type" in req.model_fields_set
        else row.outbound_auth_type
    )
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
    if "a2a_confirmation_enabled" in req.model_fields_set:
        row.a2a_confirmation_enabled = req.a2a_confirmation_enabled
    if "a2a_input_enabled" in req.model_fields_set:
        row.a2a_input_enabled = req.a2a_input_enabled


def validate_a2a_connection(row: NotificationIntegration, *, validate_path: bool = False):
    if row.protocol == "a2a" and row.outbound_url:
        try:
            endpoint = a2a_tasks_url(row.outbound_url, allow_custom_path=True)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if validate_path and endpoint.rstrip("/") != row.outbound_url.rstrip("/"):
            raise HTTPException(
                422, f"Укажите полный адрес приёма поручений A2A, например {endpoint}."
            )


async def save_system_connection(
    session, row: NotificationIntegration, req: NotificationIntegrationRequest
):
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
    if (
        row.protocol == "a2a"
        and previous_protocol != "a2a"
        and (row.outbound_auth_type == "none" and "outbound_auth_type" not in req.model_fields_set)
    ):
        raise HTTPException(422, "Выберите тип авторизации для подключения A2A.")
    update_outbound_settings(row, req)
    validate_a2a_connection(
        row,
        validate_path="outbound_url" in req.model_fields_set or previous_protocol != row.protocol,
    )
    if row.id is not None and previous_protocol == "a2a" and row.protocol != "a2a":
        # Agents inherit the system's A2A connection; switching away removes them.
        targets = (
            await session.scalars(
                select(ExternalA2AAgent).where(ExternalA2AAgent.integration_id == row.id)
            )
        ).all()
        if targets:
            if not req.delete_a2a_agents:
                raise HTTPException(
                    409, "Смена типа удалит внешних агентов A2A. Подтвердите удаление."
                )
            for target in targets:
                await session.delete(target)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "Этот слаг уже используется другой внешней системой.") from exc


async def check_tcp_connection(row: NotificationIntegration) -> int:
    """Verify that the external system's TCP port accepts connections."""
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
        raise HTTPException(
            504, f"Истекло время ожидания подключения к TCP-порту {port}."
        ) from exc
    except OSError as exc:
        raise HTTPException(502, f"Не удалось подключиться к TCP-порту {port}.") from exc
    return port


async def check_external_http(row: NotificationIntegration) -> dict:
    """Check a saved API endpoint without sending a task or changing state."""
    system = ExternalSystem.from_record(row)
    if system is None:
        raise HTTPException(409, "Укажите адрес внешней системы.")
    started = time.monotonic()
    url = httpx.URL(system.url)

    def result(stage: str, **details) -> dict:
        return {
            "method": "HEAD", "path": url.path, "stage": stage,
            "latency_ms": round((time.monotonic() - started) * 1000), **details,
        }

    try:
        headers = system.auth_headers()
    except ValueError:
        return result("credentials", status="unavailable", message="Проверьте сохранённую авторизацию.")
    try:
        client = http_clients.get_client(verify=system.effective_verify_tls, trust_env=False)
        response = await observe_http(
            "external_check", "HEAD", "Настроенный маршрут API",
            client.head(url, headers=headers, timeout=5), integration_id=row.id,
        )
    except httpx.TimeoutException:
        return result("transport", status="unavailable", message="Истекло время ожидания HTTP-ответа.")
    except httpx.ConnectError as exc:
        cause: BaseException | None = exc
        while cause is not None:
            if isinstance(cause, ssl.SSLError):
                return result("tls", status="unavailable", message="Не удалось установить защищённое соединение TLS.")
            cause = cause.__cause__
        return result("connect", status="unavailable", message="Не удалось разрешить адрес или открыть подключение.")
    except httpx.HTTPError:
        return result("transport", status="unavailable", message="Соединение прервано до получения HTTP-ответа.")

    code = response.status_code
    tls = "Проверка сертификата включена" if system.effective_verify_tls else "Проверка сертификата отключена"
    if url.scheme != "https":
        tls = "HTTP, без TLS"
    if code in (401, 403):
        message = "Сервер отклонил авторизацию HEAD."
        status = "unavailable"
    elif 200 <= code < 300:
        message = "Сервер принял HEAD. Работу команд и поручений проверяйте отдельным тестом."
        status = "ok"
    elif code in (405, 501):
        message = "Сервер ответил, но не поддерживает HEAD на этом пути."
        status = "degraded"
    else:
        message = "Сервер ответил. Сверьте путь и ожидаемый HTTP-статус."
        status = "degraded"
    return result("http", status=status, http_status=code, message=message, tls=tls)


async def delivery_logs(session, filters: JournalQuery, scope):
    query = (
        select(Job, NotificationToken.prefix, NotificationToken.integration_id, Bot.name)
        .outerjoin(NotificationToken, Job.notification_token_id == NotificationToken.id)
        .join(Bot, Job.bot_id == Bot.id)
        .where(
            scope,
            or_(
                Job.payload["kind"].as_string().in_(
                    ("notification", "assignment_event", "create_chat")
                ),
                Job.payload["bot_reply"].as_boolean().is_(True),
            ),
        )
        .order_by(Job.id.desc())
        .limit(filters.limit + 1)
    )
    if filters.before_id is not None:
        query = query.where(Job.id < filters.before_id)
    if filters.status:
        query = query.where(Job.status == filters.status)
    if filters.kind == "bot_reply":
        query = query.where(Job.payload["bot_reply"].as_boolean().is_(True))
    elif filters.kind:
        query = query.where(Job.payload["kind"].as_string() == filters.kind)
    if filters.since:
        query = query.where(Job.created_at >= filters.since)
    if filters.until:
        query = query.where(Job.created_at < filters.until)
    if filters.reference:
        reference = filters.reference
        matches = [
            Job.payload[key].as_string() == reference
            for key in ("delivered_message_id", "run_id", "request_id")
        ]
        if reference.isascii() and reference.isdecimal() and len(reference) <= 10 and int(reference) <= 2_147_483_647:
            matches.append(Job.id == int(reference))
        try:
            matches.append(Job.chat_id == uuid.UUID(reference))
        except ValueError:
            pass
        query = query.where(or_(*matches))
    rows = (await session.execute(query)).all()
    entries = [
        {
            "job_id": job.id,
            "bot_id": job.bot_id,
            "bot_name": bot_name,
            "chat_id": job.chat_id,
            "token_prefix": prefix,
            "integration_id": integration_id or job.payload.get("external_system_id"),
            "run_id": job.payload.get("run_id"),
            "request_id": job.payload.get("request_id"),
            "retry_at": job.retry_at,
            "created_at": job.created_at,
            "status": job.status,
            "attempts": job.attempts,
            "delivery_error": job.payload.get("delivery_error"),
            "kind": job.payload["kind"],
            "event_kind": job.payload.get("event_kind"),
            "text": job.payload.get("delivery_text")
            or (job.payload.get("text") if job.payload["kind"] == "notification" else None),
            "delivered_at": job.payload.get("delivered_at"),
            "delivered_message_id": job.payload.get("delivered_message_id"),
        }
        for job, prefix, integration_id, bot_name in rows[:filters.limit]
    ]
    return {
        "entries": entries,
        "next_before_id": entries[-1]["job_id"] if len(rows) > filters.limit else None,
    }
