"""Agent text intake helpers: the pre-filter and the CTS display-name lookup."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.backend import agents
from gateway.backend.integrations import HandlerRequest


def request(**overrides) -> HandlerRequest:
    values = {
        "bot_id": "123e4567-e89b-12d3-a456-426655440000",
        "chat_id": "123e4567-e89b-12d3-a456-426655440001",
        "chat_type": "personal",
        "user_id": "123e4567-e89b-12d3-a456-426655440002",
        "message_id": "message-1",
        "text": "hello",
        "internal_bot_id": "123e4567-e89b-12d3-a456-426655440003",
    }
    values.update(overrides)
    return HandlerRequest(**values)


class FakeSession:
    def __init__(self, agent):
        self.agent = agent

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def scalar(self, _statement):
        return self.agent


def patch_intake(monkeypatch, agent):
    monkeypatch.setattr(agents.db, "Session", lambda: FakeSession(agent))
    recorded = AsyncMock()
    monkeypatch.setattr(agents, "record_message_event", recorded)
    return recorded


async def test_handle_agent_text_filters_commands_and_chatter(monkeypatch):
    recorded = patch_intake(monkeypatch, SimpleNamespace(id=1))

    assert "Неизвестная команда" in await agents.handle_agent_text(
        request(text="/unknown", command="/unknown"),
    )
    assert "Неизвестная команда" in await agents.handle_agent_text(
        request(text="/unknown", command=None),
    )
    assert await agents.handle_agent_text(request(chat_type="group")) is None
    assert await agents.handle_agent_text(
        request(text="   ", metadata={"is_mentioned": True}),
    ) is None
    assert await agents.handle_agent_text(request(internal_bot_id=None)) is None
    assert await agents.handle_agent_text(request(text="hello", internal_bot_id=None)) is None
    recorded.assert_not_awaited()


async def test_handle_agent_text_without_an_assigned_agent(monkeypatch):
    recorded = patch_intake(monkeypatch, None)
    response = await agents.handle_agent_text(request(text="hello"))
    assert "только команды" in response
    recorded.assert_not_awaited()


async def test_handle_agent_text_records_the_dialog_event(monkeypatch):
    recorded = patch_intake(monkeypatch, SimpleNamespace(id=7))
    lookup = AsyncMock(return_value="Иван")
    monkeypatch.setattr(agents, "lookup_display_name", lookup)

    assert await agents.handle_agent_text(request(
        text="  hello  ",
        metadata={
            "sender_timezone": "Europe/Moscow", "reply": {"body": "original"},
            "sender_ad_login": "login", "sender_ad_domain": "corp",
        },
    )) is None
    recorded.assert_awaited_once()
    kwargs = recorded.await_args.kwargs
    assert kwargs["text"] == "hello" and kwargs["sender_name"] == "Иван"
    assert kwargs["identity"] == {"ad_login": "login", "ad_domain": "corp"}
    assert kwargs["reply"] == {"body": "original"}
    assert kwargs["sender_timezone"] == "Europe/Moscow"

    # A supplied name skips the CTS round-trip.
    lookup.reset_mock()
    await agents.handle_agent_text(request(metadata={"sender_name": "Пётр"}))
    lookup.assert_not_awaited()
    assert recorded.await_args.kwargs["sender_name"] == "Пётр"

    # Test chats and malformed user IDs skip the lookup too.
    await agents.handle_agent_text(request(metadata={"test_chat": True}))
    lookup.assert_not_awaited()
    await agents.handle_agent_text(request(user_id="not-a-uuid"))
    lookup.assert_not_awaited()


def bot(**overrides) -> SimpleNamespace:
    values = {"id": "bot", "cts_url": "https://cts.test", "secret_key": "secret"}
    values.update(overrides)
    return SimpleNamespace(**values)


class SessionFactory:
    def __init__(self, record):
        self.record = record

    def __call__(self):
        record = self.record

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def get(self, *_args):
                return record

        return Session()


async def test_lookup_display_name_requires_bot_credentials():
    assert await agents.lookup_display_name(SessionFactory(None), "bot", "user") is None
    for overrides in ({"cts_url": None}, {"secret_key": None}, {"secret_key": ""}):
        assert await agents.lookup_display_name(
            SessionFactory(bot(**overrides)), "bot", "user",
        ) is None


class Client:
    record = None
    error = None

    def __init__(self, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def find_user_by_huid(self, _huid):
        if Client.error is not None:
            raise Client.error
        return Client.record


async def test_lookup_display_name_maps_cts_payloads(monkeypatch):
    monkeypatch.setattr(agents.botx_client, "BotXClient", Client)
    factory = SessionFactory(bot())

    for record, expected in (
        ({"name": "Иван"}, "Иван"),
        ({"public_name": "ivan"}, "ivan"),
        ({"name": "", "public_name": "ivan"}, "ivan"),
        (None, None),
        ({}, None),
    ):
        Client.record, Client.error = record, None
        assert await agents.lookup_display_name(factory, "bot", "user") == expected


@pytest.mark.parametrize("error", [
    agents.botx_client.BotXClientError("down"),
    KeyError("missing"),
    TypeError("bad"),
    ValueError("bad"),
    RuntimeError("unexpected"),
])
async def test_lookup_display_name_swallows_cts_failures(monkeypatch, error):
    monkeypatch.setattr(agents.botx_client, "BotXClient", Client)
    Client.record, Client.error = None, error
    assert await agents.lookup_display_name(SessionFactory(bot()), "bot", "user") is None
