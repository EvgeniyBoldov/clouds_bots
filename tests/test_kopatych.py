import asyncio
import json
import logging
from contextlib import suppress
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main
from gateway.backend import assignment_admission, assignments
from gateway.backend.assignments import _poll_run
from gateway.backend.integrations import ExternalSystem, HandlerRequest
from gateway.backend.integrations import bot_connection
from gateway.backend.models import (
    BotSystemAccess,
    Base,
    Bot,
    InternalBot,
    KopatychRun,
    NotificationIntegration,
)


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


def test_legacy_durable_runs_transport_logs_a_deprecation_warning(caplog):
    system = ExternalSystem(
        1, "portal", "https://portal.test/api/v1/integrations/durable-runs", "bearer", "token",
    )
    with caplog.at_level(logging.WARNING, logger="gateway.backend.portal"):
        assignments.PortalClient(system, legacy=True)
    assert "deprecated" in caplog.text


async def kopatych_request(internal: InternalBot, bot_id, chat_id, payload: dict) -> HandlerRequest:
    """Собрать запрос Копатыча с привязанной внешней системой.

    Обычный текст больше не доходит до шаблонов из маршрутизации сообщений:
    им владеет агент из ``BaseBot.on_message``, а бот без агента отвечает, что
    принимает только команды. Механика поручений вынесена из бота в
    ``gateway.backend.assignments``, поэтому тесты вызывают её напрямую.
    """
    async with db.Session() as session:
        system = await session.get(NotificationIntegration, internal.external_system_id)
        connection = await bot_connection(session, system, internal.id)
    return HandlerRequest(
        bot_id=str(bot_id), chat_id=str(chat_id),
        chat_type="group" if payload.get("is_group") else "personal",
        user_id=payload["sender_id"], message_id=payload["message_id"], text=payload["text"],
        metadata={"is_mentioned": payload.get("is_mentioned", False),
                  "is_reply_to_bot": payload.get("is_reply_to_bot", False),
                  "reply": payload.get("reply")},
        internal_bot_id=str(internal.id),
        external_system=connection,
    )


@pytest.mark.asyncio
async def test_kopatych_round_trip_and_ack_recovery(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'kopatych.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "admin_token", "journal-test-admin")

    bot_id, chat_id, sender, incoming, portal_run = [uuid4() for _ in range(5)]
    async def lookup_mail(request):
        assert request.user_id == str(sender)
        return "ldap-user@example.invalid"

    monkeypatch.setattr(assignment_admission, "_resolve_sender_mail", lookup_mail)
    async with sessions.begin() as session:
        system = NotificationIntegration(
            name="Portal", description="", outbound_url="https://portal.test/api/v1/integrations/durable-runs",
        )
        session.add_all([system, Bot(id=bot_id, name="Копатыч", enabled=True)])
        await session.flush()
        internal = InternalBot(
            accesses=[BotSystemAccess(system_id=system.id, auth_type="bearer", token="fixture-connector-token", source="clouds:express")],
            name="Копатыч", template_id="kopatych", botx_id=bot_id, external_system_id=system.id,
        )
        session.add(internal)

    base = "/api/v1/integrations/assignments"
    pause = str(uuid4())
    events = [
        {"sequence": 1, "event_id": str(uuid4()), "kind": "accepted", "payload": {}},
        {"sequence": 2, "event_id": str(uuid4()), "kind": "waiting_confirmation",
         "payload": {"content": "Выполнить проверку?", "pause_id": pause,
                     "interaction": {"response_schema": {"type": "boolean"}}}},
        {"sequence": 3, "event_id": str(uuid4()), "kind": "waiting_timer",
         "payload": {"content": "Привет 1", "pause_id": str(uuid4())}},
        {"sequence": 4, "event_id": str(uuid4()), "kind": "waiting_timer",
         "payload": {"content": "Привет 2", "pause_id": str(uuid4())}},
        {"sequence": 5, "event_id": str(uuid4()), "kind": "completed",
         "payload": {"content": "Привет 3"}},
    ]
    requests = []
    phase = 2
    break_ack = True

    def mock_portal(req: httpx.Request):
        nonlocal break_ack
        assert req.headers["authorization"] == "Bearer fixture-connector-token"
        assert req.headers["x-assignment-connector"] == "clouds:express"
        path = req.url.path
        body = json.loads(req.content) if req.content else None
        requests.append((req.method, path, body))
        if path == base:
            assert body["reply_to"]["data"]["message_id"] == str(incoming)
            assert body["reply_to"]["data"]["chat_id"] == str(chat_id)
            assert body["user"]["clouds"] == str(sender)
            if not body["user"].get("mail"):
                return httpx.Response(403, json={"detail": {"code": "identity_not_linked"}})
            assert body["user"]["mail"] == "ldap-user@example.invalid"
            return httpx.Response(202, json={"run_id": str(portal_run)})
        if path.endswith("/events"):
            cursor = int(req.url.params["after_sequence"])
            return httpx.Response(200, json={
                "items": events[cursor:phase], "run_id": str(portal_run),
                "user": {"clouds": str(sender)},
                "reply_to": assignments._destination({"type": "clouds", "id": "express"}, bot_id, chat_id, incoming),
            })
        if path.endswith("/ack"):
            if break_ack:
                break_ack = False
                return httpx.Response(503)
            assert body["external_message_id"]
            return httpx.Response(204)
        if path.endswith("/responses"):
            assert body["value"] is False and body["pause_id"] == pause
            assert body["user"] == {"clouds": str(sender)}
            return httpx.Response(200, json={"status": "queued"})
        if path.endswith("/cancel"):
            return httpx.Response(200, json={"status": "cancelled"})
        raise AssertionError(path)

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_class(
        transport=httpx.MockTransport(mock_portal), **kw,
    ))

    class BotX:
        def __init__(self):
            self.sent = []

        async def reply_message(self, *, bot_id, sync_id, body, metadata):
            assert sync_id == incoming
            assert metadata["portal_event_id"]
            message_id = uuid4()
            self.sent.append((message_id, body))
            return message_id

    client = BotX()

    def payload(text="проверь", *, message_id=incoming, user=sender, mention=False, reply=None):
        return {
            "is_group": True, "is_mentioned": mention, "is_reply_to_bot": reply is not None,
            "text": text, "message_id": str(message_id), "sender_id": str(user),
            "reply": {"message_id": str(reply)} if reply else None,
        }

    try:
        assert await assignments.admit_assignment(await kopatych_request(internal, bot_id, chat_id, payload())) is None
        assert not requests
        specific = payload(mention=True)
        assert await assignments.admit_assignment(await kopatych_request(internal, bot_id, chat_id, specific)) is None
        assert await assignments.admit_assignment(await kopatych_request(internal, bot_id, chat_id, specific)) is None
        assert sum(path == base for _, path, _ in requests) == 2
        async with sessions() as session:
            run = await session.scalar(select(KopatychRun))
            request_id = run.request_id
            assert request_id != portal_run and run.run_id == portal_run
        with pytest.raises(httpx.HTTPStatusError):
            await _poll_run(sessions, client, request_id)
        async with sessions() as session:
            row = await session.get(KopatychRun, request_id)
            assert row.cursor == 1 and row.pending_ack_id
        await _poll_run(sessions, client, request_id)
        assert len(client.sent) == 2
        assert "да" in client.sent[-1][1]
        question = client.sent[-1][0]
        wrong = await assignments.answer_assignment(await kopatych_request(internal, bot_id, chat_id, payload(
            "нет", message_id=uuid4(), user=uuid4(), reply=question,
        )))
        assert "не найдено" in wrong
        assert not any(path.endswith("/responses") for _, path, _ in requests)
        await assignments.answer_assignment(await kopatych_request(internal, bot_id, chat_id, payload(
            "нет", message_id=uuid4(), reply=question,
        )))
        assert sum(path.endswith("/responses") for _, path, _ in requests) == 1
        for phase in (3, 4, 5):
            await _poll_run(sessions, client, request_id)
            assert len(client.sent) == phase
            assert client.sent[-1][1] == f"Привет {phase - 2}"
        async with client_class(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test",
            headers={"X-Admin-Token": "journal-test-admin"},
        ) as admin:
            for url in (
                f"/api/v1/admin/botx/{bot_id}/logs",
                f"/api/v1/admin/notification-integrations/{system.id}/logs",
            ):
                response = await admin.get(url)
                assert response.status_code == 200, response.text
                latest = response.json()["entries"][:3]
                assert [row["text"] for row in latest] == ["Привет 3", "Привет 2", "Привет 1"]
                assert all(row["status"] == "completed" and row["delivered_at"] for row in latest)
        async with sessions() as session:
            row = await session.scalar(select(KopatychRun))
            assert row.terminal and row.cursor == 5 and not row.pending_ack_id
    finally:
        await engine.dispose()


def test_kopatych_help_and_cancel_commands(monkeypatch):
    from gateway.bots import kopatych

    bot = kopatych.KopatychBot()
    message = HandlerRequest(
        bot_id="123e4567-e89b-12d3-a456-426655440000",
        chat_id="123e4567-e89b-12d3-a456-426655440001",
        chat_type="group", user_id="123e4567-e89b-12d3-a456-426655440002",
        message_id="message-1", text="/help", command="/help",
    )
    assert "/cancel" in asyncio.run(bot.dispatch(message)).text

    cancelled = AsyncMock(return_value="Поручение отменено.")
    monkeypatch.setattr(kopatych, "cancel_assignment", cancelled)
    cancel = HandlerRequest(**{**message.__dict__, "text": "/cancel", "command": "/cancel"})
    assert asyncio.run(bot.dispatch(cancel)).text == "Поручение отменено."
    cancelled.assert_awaited_once_with(cancel)
