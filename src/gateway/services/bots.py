"""BotX connection registration and shared bot serialisation."""
import uuid

from fastapi import HTTPException
from pybotx import BotAccountKey, BotAccountWithSecret
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import db
from ..backend import botx_client
from ..backend.bot import account_provider, bot
from ..backend.models import Bot, InternalBot
from ..bots.base import get_template
from ..schemas import BotXCreateRequest


def bot_record_response(record: Bot) -> dict:
    return {
        "bot_id": str(record.id),
        "name": record.name,
        "slug": record.slug,
        "cts_url": record.cts_url,
        "enabled": record.enabled,
        "has_key": bool(record.secret_key),
        "credential_revision": record.credential_revision,
        "notification_ready": bool(record.enabled and record.cts_url and record.secret_key),
        "default_handler": record.default_handler,
        "template_id": record.template_id,
        "template_status": "available" if get_template(record.template_id) else "unavailable",
    }


async def set_bot_slug(session, record: Bot | InternalBot, slug: str | None) -> None:
    if slug is None or slug == record.slug:
        return
    try:
        async with session.begin_nested():
            record.slug = slug
            session.add(record)
            await session.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "Bot slug is already in use") from exc


def bot_account(record: Bot) -> BotAccountWithSecret:
    """Build the pybotx credential snapshot entry for a stored connection."""
    account = BotAccountWithSecret(
        id=record.id,
        cts_url=record.cts_url,
        secret_key=record.secret_key,
        revision=record.credential_revision,
    )
    return account.model_copy(update={
        "account_key": BotAccountKey(server_id=account.host.casefold(), bot_id=record.id),
    })


async def load_accounts(session) -> list[BotAccountWithSecret]:
    """Return the snapshot of every enabled and fully configured BotX."""
    rows = await session.scalars(
        select(Bot)
        .where(
            Bot.enabled.is_(True),
            Bot.cts_url.is_not(None),
            Bot.secret_key.is_not(None),
        )
        .order_by(Bot.id)
    )
    return [bot_account(record) for record in rows]


async def check_botx_connection(record: Bot) -> int:
    """Ask CTS for the chat list and map transport failures to HTTP errors."""
    if not record.enabled or not record.cts_url or not record.secret_key:
        raise HTTPException(409, "Подключение отключено или не настроено.")
    try:
        async with botx_client.BotXClient(
            bot_id=record.id, cts_url=record.cts_url, secret_key=record.secret_key
        ) as client:
            chats = await client.list_chats()
    except TimeoutError as exc:
        raise HTTPException(504, "CTS не ответил за время проверки.") from exc
    except botx_client.BotXConnectionError as exc:
        raise HTTPException(
            502, "Не удалось связаться с CTS. Проверьте адрес и сетевой доступ."
        ) from exc
    except botx_client.BotXHTTPError as exc:
        if exc.status_code == 401:
            raise HTTPException(
                502, "Не удалось авторизовать бота в CTS. Сверьте его учётные данные."
            ) from exc
        if exc.status_code == 403:
            raise HTTPException(502, "CTS запретил боту запрашивать список чатов.") from exc
        if exc.status_code == 429:
            raise HTTPException(
                503, "CTS ограничил частоту запросов. Повторите проверку позже."
            ) from exc
        raise HTTPException(502, "CTS вернул ошибку при запросе списка чатов.") from exc
    except botx_client.BotXClientError as exc:
        raise HTTPException(502, "CTS вернул ошибку при запросе списка чатов.") from exc
    return len(chats)


def validate_botx_secret_key(secret_key: str) -> None:
    if not secret_key.strip() or "\x00" in secret_key:
        raise HTTPException(422, "Secret key is invalid")


async def register_botx(req: BotXCreateRequest, template_id: str | None):
    if (
        not req.name.strip()
        or not req.secret_key.strip()
        or "\x00" in req.name
        or "\x00" in req.secret_key
    ):
        raise HTTPException(422, "Bot name and secret key are required")
    if template_id is not None and get_template(template_id) is None:
        raise HTTPException(422, "Unknown bot template")

    async with db.Session() as session:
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
        await set_bot_slug(session, record, req.slug)
        if template_id is not None:
            await session.flush()
            linked = await session.scalar(select(InternalBot).where(InternalBot.botx_id == record.id))
            if linked:
                linked.template_id = template_id
            else:
                session.add(InternalBot(
                    name=record.name,
                    botx_id=record.id,
                    template_id=template_id,
                    default_handler=record.default_handler,
                ))
        await session.commit()
        await session.refresh(record)

    publish_botx_credentials(record)
    return bot_record_response(record)


def publish_botx_credentials(record: Bot) -> None:
    account_key = account_provider.upsert(bot_account(record))
    bot.invalidate_account(account_key)


async def set_botx_handler(session, botx_id: uuid.UUID, internal_bot_id: uuid.UUID | None):
    target = (
        await session.get(InternalBot, internal_bot_id, with_for_update=True)
        if internal_bot_id
        else None
    )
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
