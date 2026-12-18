"""Admission and user replies for existing ML Portal integrations."""
from __future__ import annotations

import logging
from uuid import UUID

import httpx
from sqlalchemy import or_, select, update

from gateway import db

from .botx_client import BotXClient, user_record_email
from .config import settings
from .integrations import HandlerRequest, bot_connection
from .models import Bot, KopatychRun, NotificationIntegration
from .portal import PortalClient, _destination, _portal, _uuid

logger = logging.getLogger("gateway.backend.assignments")


def _identity_error(exc: httpx.HTTPStatusError) -> str | None:
    if exc.response.status_code != 403:
        return None
    try:
        detail = exc.response.json().get("detail")
    except ValueError:
        return None
    return detail.get("code") if isinstance(detail, dict) else None


async def _resolve_sender_mail(request: HandlerRequest) -> str | None:
    login, domain = request.metadata.get("sender_ad_login"), request.metadata.get("sender_ad_domain")
    if not (login and domain):
        return None
    async with db.Session() as session:
        bot = await session.get(Bot, UUID(request.bot_id))
    if bot is None or not bot.cts_url or not bot.secret_key:
        return None
    async with BotXClient(
        bot_id=bot.id, cts_url=bot.cts_url, secret_key=bot.secret_key,
    ) as client:
        record = await client.find_user_by_ad(login, domain)
    if not record or _uuid(record.get("user_huid")) != UUID(request.user_id):
        return None
    return user_record_email(record)


def _answer(text: str, response_type: str | None) -> str | bool | None:
    if response_type != "boolean":
        return text.strip() or None
    value = text.strip().casefold()
    if value in {"да", "yes", "true"}:
        return True
    if value in {"нет", "no", "false"}:
        return False
    return None


def _request_client(request: HandlerRequest, *, stored_url: str | None = None) -> PortalClient | None:
    """Клиент портала для запроса бота: внешняя система, привязанная к его команде."""
    if request.external_system is None or request.internal_bot_id is None:
        return None
    return _portal(request.external_system, stored_url=stored_url)


async def admit_assignment(request: HandlerRequest) -> str | None:
    """Принять поручение текстом: создать локальный запуск и передать его в ML Portal.

    Обычный текст бота в продакшн направляется агенту из ``BaseBot.on_message``;
    эта функция сохраняет контракт приёма поручений для прямых вызовов. В группе
    поручение создаётся только при упоминании бота.
    """
    if request.chat_type == "group" and not request.metadata.get("is_mentioned"):
        return None
    if not request.text.strip():
        return None
    client = _request_client(request)
    if client is None:
        return "Подключение Копатыча к Почемучке не настроено."

    bot_id, chat_id = UUID(request.bot_id), UUID(request.chat_id)
    account_id = None if request.metadata.get("test_chat") else bot_id
    source_id = UUID(request.message_id)
    async with db.Session.begin() as session:
        local = await session.scalar(select(KopatychRun).where(
            KopatychRun.bot_id == account_id, KopatychRun.chat_id == chat_id,
            KopatychRun.source_message_id == source_id,
        ))
        if local is None:
            local = KopatychRun(
                internal_bot_id=UUID(request.internal_bot_id), bot_id=account_id,
                external_system_id=client.system.id, portal_url=str(client.base_url),
                chat_id=chat_id, sender_id=request.user_id, source_message_id=source_id,
            )
            session.add(local)
    if local.run_id is not None:
        return None
    if (
        local.internal_bot_id != UUID(request.internal_bot_id) or local.external_system_id != client.system.id
        or local.portal_url != str(client.base_url) or local.chat_id != chat_id or local.sender_id != request.user_id
    ):
        return "Подключение для этого поручения изменилось. Отправьте его новым сообщением."
    if local.status == "tenant_required":
        return "Для поручений нужен активный тенант в Почемучке."
    if local.status == "identity_not_linked":
        return "Войдите в Почемучку через LDAP и проверьте доступ к тенанту."

    reply = request.metadata.get("reply") or {}
    reference = str(reply.get("body") or "")[:1000]
    source = client.system.assignment_source()
    payload = {
        "event_id": str(local.request_id), "source": source,
        "user": {"clouds": request.user_id},
        "reply_to": _destination(source, bot_id, chat_id, source_id),
        "data": {"text": request.text, "timezone": settings.kopatych_timezone},
    }
    if reference:
        payload["data"]["referenced_context"] = {
            "text": reference, "message_id": str(reply.get("message_id") or ""),
        }
    if local.identity_mail:
        payload["user"]["mail"] = local.identity_mail
    try:
        run = await client.admit(payload)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {401, 503}:
            status = "unauthorized" if exc.response.status_code == 401 else "portal_unavailable"
            await _admission_rejected(db.Session, local.request_id, status)
            logger.warning("Почемучка отклонила поручение: HTTP %s · запрос %s",
                           exc.response.status_code, local.request_id)
            if status == "unauthorized":
                return "Почемучка отклонила авторизацию Копатыча."
            return "Почемучка сейчас не принимает поручения (HTTP 503)."
        code = _identity_error(exc)
        if code == "tenant_required":
            await _admission_rejected(db.Session, local.request_id, code)
            return "Для поручений нужен активный тенант в Почемучке."
        if code != "identity_not_linked":
            raise
        email = await _resolve_sender_mail(request) if not local.identity_mail else None
        if email is None:
            await _admission_rejected(db.Session, local.request_id, code)
            return "Войдите в Почемучку через LDAP, чтобы пользоваться Копатычем."
        async with db.Session.begin() as session:
            pending = await session.get(KopatychRun, local.request_id, with_for_update=True)
            if pending is None or pending.run_id is not None:
                return None
            pending.identity_mail = email
        payload["user"]["mail"] = email
        try:
            run = await client.admit(payload)
        except httpx.HTTPStatusError as retry:
            retry_code = _identity_error(retry)
            if retry_code in {"identity_not_linked", "tenant_required"}:
                await _admission_rejected(db.Session, local.request_id, retry_code)
                return "Войдите в Почемучку через LDAP и проверьте доступ к тенанту."
            raise
    async with db.Session.begin() as session:
        current = await session.get(KopatychRun, local.request_id, with_for_update=True)
        if current is None:
            return None
        if current.run_id is None:
            current.run_id = run.run_id
            current.status = run.status
            current.identity_mail = None
        elif current.run_id != run.run_id:
            raise ValueError("Portal changed the external run ID for an accepted request")
    logger.info("Почемучка приняла поручение · запрос %s · запуск %s", local.request_id, run.run_id)
    return None


async def answer_assignment(request: HandlerRequest) -> str | None:
    """Ответить на уточнение: пользователь ответил на сообщение Копатыча с вопросом."""
    return await _handle_assignment_reply(request, cancel=False)


async def cancel_assignment(request: HandlerRequest) -> str | None:
    """Отменить поручение: пользователь ответил /cancel на сообщение о нём или его уточнении."""
    return await _handle_assignment_reply(request, cancel=True)


async def _handle_assignment_reply(request: HandlerRequest, *, cancel: bool = False) -> str | None:
    reply_id = _uuid((request.metadata.get("reply") or {}).get("message_id"))
    if reply_id is None or (not cancel and not request.metadata.get("is_reply_to_bot")):
        return "Ответьте на сообщение Копатыча о поручении." if cancel else None
    async with db.Session() as session:
        target = (or_(KopatychRun.last_message_id == reply_id, KopatychRun.question_message_id == reply_id)
                  if cancel else KopatychRun.question_message_id == reply_id)
        run = await session.scalar(select(KopatychRun).where(
            KopatychRun.bot_id == (None if request.metadata.get("test_chat") else UUID(request.bot_id)),
            KopatychRun.chat_id == UUID(request.chat_id),
            KopatychRun.sender_id == request.user_id, KopatychRun.terminal.is_(False),
            KopatychRun.run_id.is_not(None), target,
        ))
        if run is None or request.internal_bot_id != str(run.internal_bot_id):
            return "Активное поручение для этого ответа не найдено."
        system = await session.get(NotificationIntegration, run.external_system_id)
        connection = await bot_connection(session, system, run.internal_bot_id)
    client = _portal(connection, stored_url=run.portal_url) if connection else None
    if client is None:
        return "Активное поручение для этого ответа не найдено."
    if cancel:
        await client.cancel(run.run_id, request.message_id, request.user_id)
        return None
    if run.pause_id is None:
        return "Это уточнение уже закрыто."
    value = _answer(request.text, run.response_type)
    if value is None:
        return "Ответьте «да» или «нет»." if run.response_type == "boolean" else "Отправьте текст уточнения."
    try:
        await client.reply(run.run_id, run.pause_id, request.message_id, value, request.user_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 409:
            return "Это уточнение уже закрыто. Ответьте на последний вопрос Копатыча."
        if exc.response.status_code == 422:
            return "Портал не принял ответ. Проверьте формат уточнения."
        raise
    return None


async def _admission_rejected(session_factory, request_id: UUID, status: str) -> None:
    async with session_factory.begin() as session:
        run = await session.get(KopatychRun, request_id, with_for_update=True)
        if run is not None and run.run_id is None:
            run.status = status
            run.identity_mail = None


async def mark_admission_failed(session, bot_id: UUID, message_id: str | None) -> None:
    source_id = _uuid(message_id)
    if source_id is not None:
        await session.execute(update(KopatychRun).where(
            KopatychRun.bot_id == bot_id, KopatychRun.source_message_id == source_id,
            KopatychRun.run_id.is_(None), KopatychRun.status == "pending",
        ).values(status="admission_failed"))
