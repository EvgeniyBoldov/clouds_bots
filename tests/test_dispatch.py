"""Runtime dispatch: legacy summary, template routing and external systems."""
import logging
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db
from gateway.backend import agent_confirmations
from gateway.backend.integrations import (
    EchoHandler,
    HandlerRequest,
    HandlerResult,
    HttpHandler,
)
from gateway.backend.models import Base, Bot, BotSystemAccess, Chat, InternalBot, Message, NotificationIntegration
from gateway.runtime import dispatch


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


@pytest.fixture
async def session(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dispatch.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions() as db_session:
        yield db_session
    await engine.dispose()


def request(**overrides) -> HandlerRequest:
    values = {
        "bot_id": "123e4567-e89b-12d3-a456-426655440000",
        "chat_id": "123e4567-e89b-12d3-a456-426655440001",
        "chat_type": "group",
        "user_id": "123e4567-e89b-12d3-a456-426655440002",
        "message_id": "message-1",
        "text": "hello",
    }
    values.update(overrides)
    return HandlerRequest(**values)


def test_handler_configs_are_parsed_once_and_warn_about_deprecation(monkeypatch, caplog):
    dispatch._config_cache = None
    monkeypatch.setattr(
        dispatch.settings, "handler_configs_json",
        '{"summary": {"type": "http", "url": "https://handler.test", "token": "t", "timeout": 5}}',
    )
    with caplog.at_level(logging.WARNING, logger="gateway.runtime.dispatch"):
        first = dispatch._handler_configs()
        second = dispatch._handler_configs()
    assert first is second
    assert "deprecated" in caplog.text
    assert caplog.text.count("deprecated") == 1
    handler = dispatch.resolve_handler("summary")
    assert isinstance(handler, HttpHandler)
    assert (handler.url, handler.token, handler.timeout) == ("https://handler.test", "t", 5)
    assert isinstance(dispatch.resolve_handler("missing"), EchoHandler)

    monkeypatch.setattr(dispatch.settings, "handler_configs_json", "{}")
    assert dispatch._handler_configs() == {}
    dispatch._config_cache = None


async def test_legacy_summary_rejects_personal_chats_and_missing_history(session):
    personal = await dispatch.legacy_summary(uuid.uuid4(), uuid.uuid4(), {
        "is_group": False, "text": "/summary", "sender_id": "u", "message_id": "m",
    }, session=session)
    assert "только в группе" in personal

    missing = await dispatch.legacy_summary(uuid.uuid4(), uuid.uuid4(), {
        "is_group": True, "text": "/summary", "sender_id": "u", "message_id": "m",
    }, session=session)
    assert "выключено" in missing


async def test_legacy_summary_reports_empty_period_and_sends_chunks(session, monkeypatch):
    bot_id, chat_id = uuid.uuid4(), uuid.uuid4()
    session.add(Chat(bot_id=bot_id, chat_id=chat_id, chat_type="group", handler_name="summary"))
    await session.commit()

    empty = await dispatch.legacy_summary(bot_id, chat_id, {
        "is_group": True, "text": "/summary", "sender_id": "u", "message_id": "m",
    }, session=session)
    assert "отсутствует" in empty

    now = datetime.now(UTC)
    session.add_all([
        Message(
            bot_id=bot_id, chat_id=chat_id, message_id="m1", direction="incoming",
            body="x" * 3000, sender_id="s1", sender_name="Алиса", created_at=now,
        ),
        Message(
            bot_id=bot_id, chat_id=chat_id, message_id="m2", direction="incoming",
            body="y" * 3000, sender_id="s2", sender_name="Боб",
            created_at=now + timedelta(seconds=1),
        ),
        Message(
            bot_id=bot_id, chat_id=chat_id, message_id="m3", direction="incoming",
            body="old", sender_id="s3", created_at=now - timedelta(days=30),
        ),
    ])
    await session.commit()

    calls = []

    class FakeHandler:
        async def handle(self, handler_request):
            calls.append(handler_request.context)
            if len(calls) == 1:
                return HandlerResult(text="часть 1")
            return HandlerResult(text="часть 2")

    monkeypatch.setattr(dispatch, "resolve_handler", lambda _name: FakeHandler())
    result = await dispatch.legacy_summary(bot_id, chat_id, {
        "is_group": True, "text": "/summary 7d", "sender_id": "u", "message_id": "m",
    }, session=session)
    assert result == "часть 1\nчасть 2"
    assert len(calls) == 2
    assert [part[0]["part"] for part in calls] == [1, 2]
    assert "Алиса" in calls[0][0]["text"] and "Боб" in calls[1][0]["text"]


async def test_legacy_summary_raises_on_handler_failure_and_warns_on_empty_text(
    session, monkeypatch, caplog,
):
    bot_id, chat_id = uuid.uuid4(), uuid.uuid4()
    session.add(Chat(bot_id=bot_id, chat_id=chat_id, chat_type="group", handler_name="summary"))
    session.add(Message(
        bot_id=bot_id, chat_id=chat_id, message_id="m-only", direction="incoming",
        body="hi", sender_id="s", created_at=datetime.now(UTC),
    ))
    await session.commit()
    payload = {"is_group": True, "text": "/summary", "sender_id": "u", "message_id": "m"}

    class FailingHandler:
        async def handle(self, _request):
            return HandlerResult(status="failed", error="nope")

    monkeypatch.setattr(dispatch, "resolve_handler", lambda _name: FailingHandler())
    with pytest.raises(RuntimeError, match="summary handler failed"):
        await dispatch.legacy_summary(bot_id, chat_id, payload, session=session)

    class SilentHandler:
        async def handle(self, _request):
            return HandlerResult()

    monkeypatch.setattr(dispatch, "resolve_handler", lambda _name: SilentHandler())
    with caplog.at_level(logging.WARNING, logger="gateway.runtime.dispatch"):
        result = await dispatch.legacy_summary(bot_id, chat_id, payload, session=session)
    assert result == "Не удалось сформировать саммари."
    assert "no text" in caplog.text


async def test_template_summary_is_disabled_for_bots_without_group_history(session):
    internal = InternalBot(
        name="Bot", template_id="echo", groups_enabled=False,
    )
    result = await dispatch._dispatch_template_reply(
        internal, request(text="/summary", command="/summary"), session=session,
    )
    assert result.text == "Хранение истории групп для этого бота выключено."


async def test_echo_template_with_custom_default_handler_respects_group_mentions(monkeypatch):
    record = Bot(id=uuid.uuid4(), name="bot", template_id="echo", default_handler="custom")
    monkeypatch.setattr(dispatch.settings, "handler_configs_json", "{}")
    dispatch._config_cache = None

    personal = await dispatch._dispatch_template_reply(
        record, request(chat_type="personal", text="hello"), session=None,
    )
    assert personal.text == "hello"

    group_plain = await dispatch._dispatch_template_reply(
        record, request(chat_type="group", text="hello"), session=None,
    )
    assert group_plain.text is None

    group_mentioned = await dispatch._dispatch_template_reply(
        record, request(chat_type="group", text="hello", metadata={"is_mentioned": True}),
        session=None,
    )
    assert group_mentioned.text == "hello"

    group_reply = await dispatch._dispatch_template_reply(
        record, request(chat_type="group", text="hello", metadata={"is_reply_to_bot": True}),
        session=None,
    )
    assert group_reply.text == "hello"


async def test_template_reply_raises_on_failed_handler(monkeypatch):
    async def broken(_request):
        return HandlerResult(status="failed", error="boom")

    from gateway.bots.base import TEMPLATE_REGISTRY, BaseBot, register_template

    @register_template("dispatch-broken", name="Broken")
    class BrokenBot(BaseBot):
        async def on_message(self, _request):
            return await broken(_request)

    try:
        record = Bot(id=uuid.uuid4(), name="bot", template_id="dispatch-broken")
        with pytest.raises(RuntimeError, match="dispatch-broken/- failed"):
            await dispatch._dispatch_template_reply(
                record, request(chat_type="personal", text="hello"), session=None,
            )
    finally:
        TEMPLATE_REGISTRY.pop("dispatch-broken", None)


async def test_internal_reply_prefers_a2a_answers_and_filters_unknown_commands(
    monkeypatch, session,
):
    internal = InternalBot(name="Bot", template_id="echo")
    monkeypatch.setattr(
        agent_confirmations, "admit_a2a_reply",
        AsyncMockValue("ответ на уточнение"),
    )
    answered = await dispatch._dispatch_internal_reply(
        internal, request(text="да"), session=session,
    )
    assert answered.text == "ответ на уточнение"

    monkeypatch.setattr(agent_confirmations, "admit_a2a_reply", AsyncMockValue(None))
    unknown = await dispatch._dispatch_internal_reply(
        internal, request(text="/unknown", command="/unknown"), session=session,
    )
    assert unknown.text is None

    group_text = await dispatch._dispatch_internal_reply(
        internal, request(text="hello", chat_type="group"), session=session,
    )
    assert group_text.text is None


class AsyncMockValue:
    def __init__(self, value):
        self.value = value

    async def __call__(self, *_args, **_kwargs):
        return self.value


async def test_resolve_external_system_handles_command_and_bot_bindings(
    session, caplog, monkeypatch,
):
    missing = SimpleNamespace(name="/cmd", external_system="missing")
    assert await dispatch._resolve_external_system(session, missing, None) is None
    assert "does not exist" in caplog.text

    no_url = NotificationIntegration(name="No URL", description="", slug="no-url")
    session.add(no_url)
    await session.commit()

    command_no_url = SimpleNamespace(name="/cmd", external_system="no-url")
    with caplog.at_level(logging.WARNING, logger="gateway.runtime.dispatch"):
        assert await dispatch._resolve_external_system(session, command_no_url, None) is None
    assert "has no outbound URL" in caplog.text

    system = NotificationIntegration(
        name="Portal", description="", slug="portal",
        outbound_url="https://portal.test/api",
    )
    session.add(system)
    bot_id = uuid.uuid4()
    session.add(Bot(id=bot_id, name="bot"))
    await session.commit()

    bound = InternalBot(name="Bound", template_id="echo", external_system_id=system.id,
                        accesses=[BotSystemAccess(system_id=system.id, auth_type="none")])
    session.add(bound)
    await session.flush()
    connection = await dispatch._resolve_external_system(
        session, SimpleNamespace(name="/cmd", external_system="portal"), bound,
    )
    assert connection is not None and connection.slug == "portal"

    # Internal bots that point at a deleted integration are configuration errors.
    orphan = InternalBot(name="Orphan", template_id="echo", external_system_id=9999)
    with caplog.at_level(logging.WARNING, logger="gateway.runtime.dispatch"):
        assert await dispatch._resolve_external_system(session, None, orphan) is None
    assert "which does not exist" in caplog.text

    no_url_internal = InternalBot(
        name="NoUrl", template_id="echo", external_system_id=no_url.id,
    )
    with caplog.at_level(logging.WARNING, logger="gateway.runtime.dispatch"):
        assert await dispatch._resolve_external_system(session, None, no_url_internal) is None
    assert "has no outbound URL" in caplog.text

    resolved = await dispatch._resolve_external_system(session, None, bound)
    assert resolved is not None and resolved.slug == "portal"
    assert await dispatch._resolve_external_system(session, None, Bot(id=bot_id, name="plain")) is None


async def test_system_connection_handles_missing_record(session):
    assert await dispatch.bot_connection(session, None, None) is None


async def test_dispatch_queued_reply_builds_request_metadata_and_chat_settings(
    session, monkeypatch,
):
    internal = InternalBot(name="Bot", template_id="echo")
    session.add(internal)
    await session.commit()
    bot_id, chat_id, source_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(agent_confirmations, "admit_a2a_reply", AsyncMockValue(None))

    reply = await dispatch.dispatch_queued_reply(
        internal, bot_id, chat_id, {
            "sender_id": str(source_id), "message_id": "m-1", "text": "текст",
            "is_group": True, "command": "/ping",
            "chat_settings": {
                "create_request": {"chat_name": "x"}, "a2a_run_credentials": "secret",
            },
            "is_mentioned": True, "reply": {"body": "ref", "message_id": "r"},
            "sender_name": "Иван", "sender_timezone": "UTC",
            "sender_ad_login": "login", "sender_ad_domain": "corp",
            "button_source_id": "b", "button_data": {"selection": "x"},
        }, session=session,
    )
    assert reply.text == "pong"


async def test_dispatch_queued_message_can_own_its_session(session, monkeypatch):
    internal = InternalBot(name="Bot", template_id="echo")
    session.add(internal)
    await session.commit()
    seen = {}

    async def fake_reply(bot_record, bot_id, chat_id, payload, *, session):
        seen["has_session"] = session is not None
        return HandlerResult(text="owned")

    monkeypatch.setattr(dispatch, "dispatch_queued_reply", fake_reply)
    text = await dispatch.dispatch_queued_message(
        internal, uuid.uuid4(), uuid.uuid4(), {
            "sender_id": "u", "message_id": "m", "text": "/ping",
        },
    )
    assert text == "owned" and seen["has_session"] is True


async def test_echo_default_handler_falls_back_for_deleted_external_system(monkeypatch):
    record = Bot(
        id=uuid.uuid4(), name="bot", template_id="echo", default_handler="custom",
        credential_revision=1,
    )
    monkeypatch.setattr(dispatch.settings, "handler_configs_json", "{}")
    dispatch._config_cache = None
    result = await dispatch._dispatch_template_reply(
        record, request(chat_type="personal", text="hi"), session=None,
    )
    assert result.text == "hi"
