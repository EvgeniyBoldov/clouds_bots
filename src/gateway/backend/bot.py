"""pybotx BotX ingress with a database-refreshed local credential snapshot."""
import logging
import uuid
from collections.abc import Iterator
from threading import RLock
from urllib.parse import urlsplit

import httpx
from pybotx import (
    Bot,
    BotAccountKey,
    BotAccountProvider,
    BotAccountWithSecret,
    BotMenu,
    HandlerCollector,
    IncomingMessage,
    StatusRecipient,
    UnknownBotAccountError,
    build_default_httpx_limits,
    build_default_httpx_timeout,
)
from pybotx.bot.exceptions import AmbiguousBotAccountError
from sqlalchemy import select

from .. import db
from ..bots.base import get_template, message_command
from . import metrics
from .a2a import A2A_CONFIRM_COMMAND
from .chats import PERSONAL_TYPES, lock_chat, record_chat, template_chat_settings
from .config import settings
from .identity import display_name, safe_timezone
from .models import Bot as BotRecord
from .models import InboundEvent, InternalBot, Job, Message, UserGrant

collector = HandlerCollector()
logger = logging.getLogger("gateway")


def _drop(reason: str, *, bot_id, chat_id, message_id, level: int = logging.DEBUG) -> None:
    """Count and explain an ingress exit that produced no job."""
    metrics.ingress_dropped(reason)
    logger.log(
        level,
        "Inbound message dropped: reason=%s bot_id=%s chat_id=%s message_id=%s",
        reason, bot_id, chat_id, message_id,
    )


class RuntimeBotAccountProvider(BotAccountProvider):
    """Synchronous BotX credential lookup backed by a replaceable local snapshot."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._accounts: dict[BotAccountKey, BotAccountWithSecret] = {}

    def get_account(self, key: BotAccountKey) -> BotAccountWithSecret:
        with self._lock:
            account = self._accounts.get(key)
        if account is None:
            raise UnknownBotAccountError(key.bot_id)
        return account

    def get_account_by_bot_id(self, bot_id: uuid.UUID) -> BotAccountWithSecret:
        with self._lock:
            matches = [account for key, account in self._accounts.items() if key.bot_id == bot_id]
        if not matches:
            raise UnknownBotAccountError(bot_id)
        if len(matches) > 1:
            raise AmbiguousBotAccountError(bot_id)
        return matches[0]

    def resolve_incoming_account_key(
        self, *, bot_id: uuid.UUID, host: str | None
    ) -> BotAccountKey:
        incoming_host = None
        if host:
            parsed = urlsplit(host if "://" in host else f"//{host}")
            incoming_host = (parsed.hostname or host).casefold()
        with self._lock:
            matches = [
                key for key, account in self._accounts.items()
                if key.bot_id == bot_id and (
                    incoming_host is None or account.host.casefold() == incoming_host
                )
            ]
        if not matches:
            raise UnknownBotAccountError(bot_id)
        if len(matches) > 1:
            raise AmbiguousBotAccountError(bot_id)
        return matches[0]

    def iter_bot_accounts(self) -> Iterator[BotAccountWithSecret]:
        with self._lock:
            return iter(tuple(self._accounts.values()))

    def replace_all(self, accounts: list[BotAccountWithSecret]) -> None:
        with self._lock:
            self._accounts = {account.account_key: account for account in accounts if account.account_key}

    def upsert(self, account: BotAccountWithSecret) -> BotAccountKey:
        key = account.account_key
        if key is None:
            host = account.host.casefold()
            key = BotAccountKey(server_id=host, bot_id=account.id)
            account = account.model_copy(update={"account_key": key})
        with self._lock:
            for previous_key in tuple(self._accounts):
                if previous_key.bot_id == account.id and previous_key != key:
                    del self._accounts[previous_key]
            self._accounts[key] = account
        return key


account_provider = RuntimeBotAccountProvider()


def _identifier(value: object) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


async def _has_use_grant(session, internal_bot_id: uuid.UUID, user_id: str) -> bool:
    return await session.scalar(select(UserGrant.id).where(
        UserGrant.internal_bot_id == internal_bot_id,
        UserGrant.user_id == user_id,
        UserGrant.permission == "use",
    ).limit(1)) is not None


class RuntimeBot(Bot):
    async def get_status(self, status_recipient: StatusRecipient) -> BotMenu:
        menu = await super().get_status(status_recipient)
        bot_id = status_recipient.bot_id
        is_group = str(status_recipient.chat_type).lower() not in PERSONAL_TYPES
        async with db.Session() as session:
            internal_bot = await session.scalar(select(InternalBot).join(
                BotRecord, InternalBot.botx_id == BotRecord.id,
            ).where(BotRecord.id == bot_id, BotRecord.enabled.is_(True)))
            if internal_bot is None or (is_group and not internal_bot.groups_enabled):
                return BotMenu({})
            registration = get_template(internal_bot.template_id)
            if registration is None:
                return BotMenu({})
            has_grant = await _has_use_grant(session, internal_bot.id, str(status_recipient.huid))
        return BotMenu(menu | registration.bot_class.native_commands(is_group=is_group, has_grant=has_grant))


@collector.default_message_handler
async def incoming_message(message: IncomingMessage, bot: Bot) -> None:
    """Persist messages and route group commands, mentions and replies."""
    bot_id = _identifier(message.bot.id)
    chat_id = _identifier(message.chat.id)
    user_id = str(message.sender.huid)
    # eXpress sends the directory name and the device zone in the callback itself.
    sender_name = display_name(getattr(message.sender, "username", None))
    sender_timezone = safe_timezone(getattr(getattr(message.sender, "device", None), "timezone", None))
    message_id = str(message.sync_id)
    body = message.body
    # IncomingMessage exposes structured mention entities; never infer mentions from plain text.
    mentions = message.mentions
    is_mentioned = any(
        str(mention.entity_id) == str(bot_id)
        for mention_type in ("contacts", "users")
        for mention in getattr(mentions, mention_type, ())
    )
    reply = message.reply
    is_reply_to_bot = bool(reply and str(reply.author_id) == str(bot_id))
    button_source_id = getattr(message, "source_sync_id", None)

    raw_chat_type = str(getattr(message.chat, "type", "unknown")).lower()
    personal = raw_chat_type in PERSONAL_TYPES
    chat_type = "personal" if personal else "group"
    is_group = not personal
    user_huid = _identifier(message.sender.huid) if personal else None
    async with db.Session() as session:
        bot_record = await session.get(BotRecord, bot_id)
        if bot_record is None or not bot_record.enabled:
            _drop("bot_disabled", bot_id=bot_id, chat_id=chat_id, message_id=message_id,
                  level=logging.WARNING)
            return
        internal_bot = await session.scalar(select(InternalBot).where(InternalBot.botx_id == bot_id))
        if internal_bot is None:
            _drop("no_internal_bot", bot_id=bot_id, chat_id=chat_id, message_id=message_id,
                  level=logging.WARNING)
            return
        if is_group and not internal_bot.groups_enabled:
            _drop("groups_disabled", bot_id=bot_id, chat_id=chat_id, message_id=message_id,
                  level=logging.INFO)
            return
        registration = get_template(internal_bot.template_id)
        template_class = registration.bot_class if registration else None
        command = message_command(body)
        addressed_text = not command and (is_mentioned or is_reply_to_bot)
        can_dispatch = True
        # Personal chats, text addressed to the bot and some command backends need a "use" grant.
        backend_requires_grant = bool(command and template_class and template_class.requires_grant_in_groups)
        if not is_group or addressed_text or backend_requires_grant or command == A2A_CONFIRM_COMMAND:
            can_dispatch = await _has_use_grant(session, internal_bot.id, user_id)
            if personal and not can_dispatch:
                _drop("no_grant", bot_id=bot_id, chat_id=chat_id, message_id=message_id,
                      level=logging.INFO)
                return
        await lock_chat(session, bot_id, user_huid or chat_id)
        prior = await session.scalar(select(InboundEvent).where(InboundEvent.bot_id == bot_id, InboundEvent.message_id == message_id))
        if prior:
            _drop("duplicate", bot_id=bot_id, chat_id=chat_id, message_id=message_id)
            return
        chat = await record_chat(session, bot_id, chat_id, chat_type, user_huid=user_huid)
        keep_history = is_group or chat.history_enabled
        if not keep_history and not can_dispatch:
            _drop("history_off", bot_id=bot_id, chat_id=chat_id, message_id=message_id)
            return
        session.add(InboundEvent(bot_id=bot_id, message_id=message_id, chat_id=chat_id,
                                 payload={"sender_id": user_id, "sender_name": sender_name,
                                          "chat_type": chat_type,
                                          "is_group": is_group, "is_mentioned": is_mentioned,
                                          "is_reply_to_bot": is_reply_to_bot}))
        if keep_history:
            session.add(Message(bot_id=bot_id, chat_id=chat_id, message_id=message_id,
                                sender_id=user_id, sender_name=sender_name,
                                direction="incoming", body=body,
                                metadata_json={"chat_type": chat_type, "is_mentioned": is_mentioned,
                                               "is_reply_to_bot": is_reply_to_bot}))
        if not can_dispatch:
            await session.commit()
            return
        session.add(Job(bot_id=bot_id, chat_id=chat_id, payload={"kind": "message", "text": body,
                    "internal_bot_id": str(internal_bot.id),
                    "retain_content": keep_history,
                    "message_id": message_id, "sender_id": user_id,
                    "sender_name": sender_name, "sender_timezone": sender_timezone,
                    "command": command,
                    **({"button_source_id": str(button_source_id), "button_data": message.data}
                       if button_source_id is not None else {}),
                    # Данные чата (например, запрос создания чата) — бот читает
                    # их из metadata["chat_settings"] будущих сообщений.
                    "chat_settings": template_chat_settings(chat.settings),
                    **({"sender_ad_login": getattr(message.sender, "ad_login", None),
                        "sender_ad_domain": getattr(message.sender, "ad_domain", None)}
                        if not command or (template_class and template_class.needs_sender_identity) else {}),
                    "is_group": is_group, "is_mentioned": is_mentioned,
                    "is_reply_to_bot": is_reply_to_bot,
                    "reply": ({"author_id": str(reply.author_id), "message_id": str(reply.sync_id),
                               "body": reply.body} if reply else None)}))
        await session.commit()


def make_bot() -> Bot:
    httpx_client = None
    if not settings.botx_verify_tls:
        httpx_client = httpx.AsyncClient(
            verify=False, timeout=build_default_httpx_timeout(), limits=build_default_httpx_limits(),
        )
    return RuntimeBot(collectors=[collector], account_provider=account_provider, httpx_client=httpx_client)


bot = make_bot()
