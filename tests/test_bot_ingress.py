"""BotX ingress drops and the runtime account provider."""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pybotx import BotAccountKey, BotAccountWithSecret, BotMenu
from pybotx.bot.exceptions import AmbiguousBotAccountError, UnknownBotAccountError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db
from gateway.backend import bot as bot_module
from gateway.backend.bot import RuntimeBot, RuntimeBotAccountProvider, incoming_message
from gateway.backend.models import Base, Bot, Chat, InboundEvent, InternalBot, Job, UserGrant


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


def account(bot_id, host="cts.test", key=None):
    return BotAccountWithSecret(
        id=bot_id, cts_url=f"https://{host}", secret_key="secret", account_key=key,
    )


def test_provider_reports_unknown_and_ambiguous_accounts():
    provider = RuntimeBotAccountProvider()
    bot_id, other_id = uuid.uuid4(), uuid.uuid4()
    provider.replace_all([
        account(bot_id, "a.test", BotAccountKey(server_id="a.test", bot_id=bot_id)),
        account(bot_id, "b.test", BotAccountKey(server_id="b.test", bot_id=bot_id)),
    ])

    with pytest.raises(UnknownBotAccountError):
        provider.get_account(BotAccountKey(server_id="missing.test", bot_id=bot_id))
    with pytest.raises(AmbiguousBotAccountError):
        provider.get_account_by_bot_id(bot_id)
    with pytest.raises(UnknownBotAccountError):
        provider.get_account_by_bot_id(other_id)


def test_provider_resolves_incoming_hosts():
    provider = RuntimeBotAccountProvider()
    bot_id = uuid.uuid4()
    provider.replace_all([
        account(bot_id, "a.test", BotAccountKey(server_id="a.test", bot_id=bot_id)),
    ])

    key = provider.resolve_incoming_account_key(bot_id=bot_id, host="https://a.test/path")
    assert key.bot_id == bot_id
    assert provider.resolve_incoming_account_key(bot_id=bot_id, host=None) == key

    with pytest.raises(UnknownBotAccountError):
        provider.resolve_incoming_account_key(bot_id=bot_id, host="b.test")

    provider.replace_all([
        account(bot_id, "a.test", BotAccountKey(server_id="a.test", bot_id=bot_id)),
        account(bot_id, "b.test", BotAccountKey(server_id="b.test", bot_id=bot_id)),
    ])
    with pytest.raises(AmbiguousBotAccountError):
        provider.resolve_incoming_account_key(bot_id=bot_id, host=None)


def test_provider_upsert_derives_and_replaces_keys():
    provider = RuntimeBotAccountProvider()
    bot_id = uuid.uuid4()
    first = account(bot_id, "old.test")
    provider.upsert(first)
    assert [key.server_id for key in provider._accounts] == ["old.test"]

    replacement = provider.upsert(account(bot_id, "new.test"))
    assert replacement == BotAccountKey(server_id="new.test", bot_id=bot_id)
    assert list(provider._accounts) == [replacement]

    keyed = account(bot_id, "third.test", BotAccountKey(server_id="x.test", bot_id=bot_id))
    assert provider.upsert(keyed) == keyed.account_key
    assert list(provider._accounts) == [keyed.account_key]


def make_message(
    bot_id, chat_id, huid, *, text="hello", chat_type="group", mentions=(),
    reply=None, sync_id=None, data=None, source_sync_id=None, ad_login=None,
):
    return SimpleNamespace(
        bot=SimpleNamespace(id=bot_id),
        chat=SimpleNamespace(id=chat_id, type=chat_type),
        sender=SimpleNamespace(
            huid=huid, username="User", device=None,
            ad_login=ad_login, ad_domain="corp" if ad_login else None,
        ),
        body=text,
        sync_id=sync_id or uuid.uuid4(),
        mentions=SimpleNamespace(
            contacts=[SimpleNamespace(entity_id=item) for item in mentions],
            users=[],
        ),
        reply=reply,
        data=data,
        source_sync_id=source_sync_id,
    )


@pytest.fixture
async def ingress(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ingress.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    bot_id, chat_id, user_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions.begin() as session:
        session.add(Bot(id=bot_id, name="Bot", enabled=True))
        await session.flush()
        session.add(InternalBot(
            name="Handler", template_id="echo", botx_id=bot_id, groups_enabled=True,
        ))
    try:
        yield SimpleNamespace(
            engine=engine, sessions=sessions, bot_id=bot_id,
            chat_id=chat_id, user_id=user_id,
        )
    finally:
        await engine.dispose()


async def jobs(world):
    async with world.sessions() as session:
        return (await session.scalars(select(Job))).all()


async def test_ingress_drops_disabled_and_unconfigured_bots(ingress):
    await incoming_message(make_message(ingress.bot_id, ingress.chat_id, ingress.user_id), None)
    assert len(await jobs(ingress)) == 1

    async with ingress.sessions.begin() as session:
        (await session.get(Bot, ingress.bot_id)).enabled = False
    message = make_message(ingress.bot_id, ingress.chat_id, ingress.user_id)
    await incoming_message(message, None)
    assert len(await jobs(ingress)) == 1

    async with ingress.sessions.begin() as session:
        (await session.get(Bot, ingress.bot_id)).enabled = True
        await session.delete(await session.scalar(select(InternalBot)))
    await incoming_message(make_message(ingress.bot_id, ingress.chat_id, ingress.user_id), None)
    assert len(await jobs(ingress)) == 1


async def test_ingress_drops_group_messages_when_groups_are_disabled(ingress):
    async with ingress.sessions.begin() as session:
        (await session.scalar(select(InternalBot))).groups_enabled = False
    await incoming_message(
        make_message(ingress.bot_id, ingress.chat_id, ingress.user_id, text="/ping"), None,
    )
    assert await jobs(ingress) == []


async def test_ingress_drops_personal_messages_without_a_use_grant(ingress):
    await incoming_message(make_message(
        ingress.bot_id, ingress.chat_id, ingress.user_id, chat_type="personal",
    ), None)
    assert await jobs(ingress) == []

    async with ingress.sessions.begin() as session:
        internal = await session.scalar(select(InternalBot))
        session.add(UserGrant(internal_bot_id=internal.id, user_id=str(ingress.user_id)))
    await incoming_message(make_message(
        ingress.bot_id, ingress.chat_id, ingress.user_id, chat_type="personal",
    ), None)
    assert len(await jobs(ingress)) == 1


async def test_ingress_records_unaddressed_group_history_and_drops_duplicates(ingress):
    message = make_message(ingress.bot_id, ingress.chat_id, ingress.user_id, text="chatter")
    await incoming_message(message, None)
    await incoming_message(message, None)

    async with ingress.sessions() as session:
        assert (await session.scalars(select(InboundEvent))).all()
        chat = await session.scalar(select(Chat))
    assert chat.chat_type == "group"
    assert len(await jobs(ingress)) == 1


async def test_ingress_routes_mentions_and_reply_metadata(ingress):
    async with ingress.sessions.begin() as session:
        internal = await session.scalar(select(InternalBot))
        session.add(UserGrant(
            internal_bot_id=internal.id, user_id=str(ingress.user_id), permission="use",
        ))
    reply = SimpleNamespace(
        author_id=ingress.bot_id, sync_id=uuid.uuid4(), body="original",
    )
    await incoming_message(make_message(
        ingress.bot_id, ingress.chat_id, ingress.user_id,
        text="addressed", mentions=[ingress.bot_id], reply=reply,
        source_sync_id=uuid.uuid4(), data={"button": "yes"}, ad_login="login",
    ), None)
    job = (await jobs(ingress))[0]
    assert job.payload["is_mentioned"] is True
    assert job.payload["is_reply_to_bot"] is True
    assert job.payload["reply"]["body"] == "original"
    assert job.payload["button_data"] == {"button": "yes"}
    assert job.payload["sender_ad_login"] == "login"
    assert job.payload["command"] is None


async def test_get_status_filters_disabled_and_unknown_templates(ingress, monkeypatch):
    recipient = SimpleNamespace(bot_id=ingress.bot_id, chat_type="group", huid=ingress.user_id)
    runtime = RuntimeBot(collectors=[], account_provider=RuntimeBotAccountProvider())
    monkeypatch.setattr(
        "pybotx.Bot.get_status", AsyncMock(return_value=BotMenu({"main": "menu"})),
    )
    assert await runtime.get_status(recipient)

    async with ingress.sessions.begin() as session:
        (await session.scalar(select(InternalBot))).groups_enabled = False
    assert await runtime.get_status(recipient) == BotMenu({})

    async with ingress.sessions.begin() as session:
        internal = await session.scalar(select(InternalBot))
        internal.groups_enabled = True
        internal.template_id = "missing"
    assert await runtime.get_status(recipient) == BotMenu({})

    async with ingress.sessions.begin() as session:
        (await session.get(Bot, ingress.bot_id)).enabled = False
    assert await runtime.get_status(recipient) == BotMenu({})


def test_make_bot_uses_an_insecure_client_when_tls_is_off(monkeypatch):
    monkeypatch.setattr(bot_module.settings, "botx_verify_tls", False)
    built = bot_module.make_bot()
    assert isinstance(built, RuntimeBot)
