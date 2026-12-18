import asyncio
from contextlib import suppress
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, call
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main, worker
from gateway.backend import botx_client, chats
from gateway.backend.bot import incoming_message
from gateway.backend.botx_client import BotXConnectionError, BotXHTTPError
from gateway.backend.integrations import HandlerResult
from gateway.backend.models import (
    Base,
    Bot,
    BotSystemAccess,
    Chat,
    InternalBot,
    Job,
    KopatychRun,
    NotificationIntegration,
    NotificationRoute,
    NotificationToken,
    UserGrant,
)
from gateway.runtime import dispatch, jobs


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


async def test_jobs_restart_recovers_inflight_jobs_before_resuming(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'restart.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    bot_client = object()
    bot_id, chat_id = uuid4(), uuid4()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add_all([
                Job(bot_id=bot_id, chat_id=chat_id, status="processing", payload={"kind": "message"}),
                Job(bot_id=bot_id, chat_id=chat_id, status="processing", payload={
                    "kind": "notification", "delivered_at": "2026-12-07T00:00:00+00:00",
                }),
            ])

        async def resume(client):
            assert client is bot_client
            async with sessions() as session:
                pending, confirmed = (await session.scalars(select(Job).order_by(Job.id))).all()
            assert pending.status == "pending"
            assert confirmed.status == "uncertain"
            assert confirmed.payload["delivery_error"] == "worker_restarted_after_delivery"

        process = AsyncMock(side_effect=resume)
        monkeypatch.setattr(worker, "process_jobs", process)
        await worker._recover_jobs_and_process(bot_client)
        process.assert_awaited_once_with(bot_client)
    finally:
        await engine.dispose()


async def test_notifications_are_queued_and_forwarded_after_incoming_jobs(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'gateway.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "notification_token", "notification-secret")
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(main.settings, "worker_poll_seconds", 0.01)

    bot_id, chat_id, disabled_id = uuid4(), uuid4(), uuid4()
    payload = {"bot_id": str(bot_id), "chat_id": str(chat_id), "text": "Deploy finished\n"}
    headers = {"X-API-Key": "notification-secret"}
    url = "/api/v1/notifications"

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add_all([
                Bot(id=bot_id, name="test", cts_url="https://cts.example.org", secret_key="bot-secret"),
                Bot(id=disabled_id, name="disabled", enabled=False),
            ])
            await session.flush()
            session.add(InternalBot(botx_id=bot_id, name="test handler"))
            incoming = Job(bot_id=bot_id, chat_id=chat_id, payload={
                "kind": "message", "retain_content": False,
                "button_source_id": str(uuid4()), "button_data": {"selection": "private"},
            })
            session.add(incoming)
            await session.flush()
            # Уведомления доставляются только в известные шлюзу личные чаты.
            session.add_all([
                Chat(bot_id=bot_id, chat_id=chat_id, chat_type="personal", user_huid=uuid4()),
                Chat(bot_id=bot_id, chat_id=uuid4(), chat_type="group"),
            ])
        monkeypatch.setattr(dispatch, "dispatch_queued_reply", AsyncMock(return_value=HandlerResult(text="reply")))
        # A rejected send did not create a message and can be attempted again.
        rejected_send = BotXHTTPError("POST", "https://cts.example.org", 422, "Rejected")
        deliver = AsyncMock(side_effect=[rejected_send, None, rejected_send, rejected_send, rejected_send])
        monkeypatch.setattr(jobs, "deliver_notification", deliver)
        send = AsyncMock()

        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.post(url, json=payload)).status_code == 401
            assert (await client.get("/api/v1/admin/bots", headers=headers)).status_code == 401
            assert (await client.post(url, headers=headers, json=payload | {"text": " \n"})).status_code == 422
            assert (await client.post(url, headers=headers, json=payload | {
                "bot_id": str(disabled_id),
            })).status_code == 404
            assert (await client.get(f"{url}/{incoming.id}", headers=headers)).status_code == 404
            # Уведомления уходят только в личный чат с ботом.
            assert (await client.post(url, headers=headers, json=payload | {
                "chat_id": str(uuid4()),
            })).status_code == 404
            async with sessions() as session:
                group_chat = await session.scalar(select(Chat).where(Chat.chat_type == "group"))
            assert (await client.post(url, headers=headers, json=payload | {
                "chat_id": str(group_chat.chat_id),
            })).status_code == 422

            response = await client.post(url, headers=headers, json=payload)
            assert response.status_code == 202
            job_id = response.json()["job_id"]
            assert response.json()["status"] == "pending"
            status_url = f"{url}/{job_id}"
            assert (await client.get(status_url)).status_code == 401
            assert (await client.get(status_url, headers=headers)).json() == {
                "job_id": job_id, "status": "pending", "attempts": 0,
            }

            rejected = await client.post(
                url, headers={"X-Admin-Token": "admin-secret"}, json=payload | {"text": "failed"},
            )
            assert rejected.status_code == 202
            failed_id = rejected.json()["job_id"]

            worker = asyncio.create_task(main.process_jobs(SimpleNamespace(send_message=send)))
            try:
                async with asyncio.timeout(5):
                    while True:
                        failed = (await client.get(f"{url}/{failed_id}", headers=headers)).json()
                        if failed["status"] == "failed":
                            break
                        if worker.done():
                            await worker
                        await asyncio.sleep(0.01)
                assert failed["attempts"] == 3
                assert (await client.get(status_url, headers=headers)).json() == {
                    "job_id": job_id, "status": "completed", "attempts": 2,
                }
                assert send.await_args_list == [
                    call(bot_id=bot_id, chat_id=chat_id, body="reply"),
                ]
                async with sessions() as session:
                    handled = await session.get(Job, incoming.id)
                    assert handled.status == "completed"
                    assert {"button_source_id", "button_data"}.isdisjoint(handled.payload)
                assert deliver.await_args_list == [
                    call(bot_id, chat_id, payload["text"], "https://cts.example.org", "bot-secret"),
                    call(bot_id, chat_id, payload["text"], "https://cts.example.org", "bot-secret"),
                    call(bot_id, chat_id, "failed", "https://cts.example.org", "bot-secret"),
                    call(bot_id, chat_id, "failed", "https://cts.example.org", "bot-secret"),
                    call(bot_id, chat_id, "failed", "https://cts.example.org", "bot-secret"),
                ]
            finally:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
    finally:
        await engine.dispose()


class FakeBotXClient:
    users: ClassVar[dict] = {}
    created: ClassVar[list] = []
    admins: ClassVar[list] = []
    failure: ClassVar[Exception | None] = None
    personal: ClassVar[dict] = {}

    def __init__(self, **_kwargs) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        return None

    async def find_user_by_email(self, email: str):
        if FakeBotXClient.failure:
            raise FakeBotXClient.failure
        return FakeBotXClient.users.get(email)

    async def create_chat(self, name: str, chat_type: str, members: list):
        if FakeBotXClient.failure:
            raise FakeBotXClient.failure
        chat_id = uuid4()
        FakeBotXClient.created.append((name, chat_type, tuple(members), chat_id))
        return chat_id

    async def add_chat_admins(self, chat_id, user_huids):
        if FakeBotXClient.failure:
            raise FakeBotXClient.failure
        FakeBotXClient.admins.append((chat_id, tuple(user_huids)))

    async def find_personal_chat(self, user_huid):
        return self.personal.get(user_huid)


async def test_notification_can_target_a_user(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'gateway.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "notification_token", "notification-secret")
    monkeypatch.setattr(botx_client, "BotXClient", FakeBotXClient)
    monkeypatch.setattr(chats, "BotXClient", FakeBotXClient)

    bot_id, user_huid, other_huid = uuid4(), uuid4(), uuid4()
    FakeBotXClient.users = {"user@example.org": {"user_huid": str(user_huid)}}
    headers = {"X-API-Key": "notification-secret"}
    url = "/api/v1/messages"

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add(Bot(id=bot_id, name="test", cts_url="https://cts.example.org", secret_key="bot-secret"))

        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            both = await client.post(url, headers=headers, json={
                "bot_id": str(bot_id), "email": "user@example.org",
                "user_huid": str(user_huid), "text": "hi",
            })
            assert both.status_code == 422

            unknown = await client.post(url, headers=headers, json={
                "bot_id": str(bot_id), "email": "missing@example.org", "text": "hi",
            })
            assert unknown.status_code == 404
            assert FakeBotXClient.created == []

            FakeBotXClient.failure = BotXConnectionError("CTS is down")
            broken = await client.post(url, headers=headers, json={
                "bot_id": str(bot_id), "email": "user@example.org", "text": "hi",
            })
            assert broken.status_code == 502
            FakeBotXClient.failure = None

            delivered = await client.post(url, headers=headers, json={
                "bot_id": str(bot_id), "email": "user@example.org", "text": "First",
            })
            assert delivered.status_code == 202, delivered.text
            assert delivered.json()["user_huid"] == str(user_huid)
            created_chat_id = delivered.json()["chat_id"]
            assert FakeBotXClient.created == [
                ("Personal chat", "chat", (user_huid,), UUID(created_chat_id)),
            ]

            async with sessions() as session:
                job = await session.scalar(select(Job).where(Job.id == delivered.json()["job_id"]))
                assert job.chat_id == UUID(created_chat_id)
                assert job.payload == {"text": "First", "kind": "notification", "user_huid": str(user_huid)}
                chat = await session.scalar(
                    select(Chat).where(Chat.bot_id == bot_id, Chat.chat_id == UUID(created_chat_id))
                )
                assert chat.chat_type == "personal"
                assert chat.user_huid == user_huid

            again = await client.post(url, headers=headers, json={
                "bot_id": str(bot_id), "email": "user@example.org", "text": "Second",
            })
            assert again.status_code == 202
            assert again.json()["chat_id"] == created_chat_id
            assert len(FakeBotXClient.created) == 1

            by_huid = await client.post(url, headers=headers, json={
                "bot_id": str(bot_id), "user_huid": str(other_huid), "text": "Direct",
            })
            assert by_huid.status_code == 202
            assert by_huid.json()["user_huid"] == str(other_huid)
            assert by_huid.json()["chat_id"] != created_chat_id
            assert len(FakeBotXClient.created) == 2

            other_existing_user, existing_chat = uuid4(), uuid4()
            monkeypatch.setattr(FakeBotXClient, "personal", {other_existing_user: existing_chat})
            found = await client.post(url, headers=headers, json={
                "bot_id": str(bot_id), "user_huid": str(other_existing_user), "text": "Reuse",
            })
            assert found.status_code == 202
            assert found.json()["chat_id"] == str(existing_chat)
            assert len(FakeBotXClient.created) == 2
    finally:
        FakeBotXClient.users, FakeBotXClient.created, FakeBotXClient.failure = {}, [], None
        await engine.dispose()


async def test_user_targeted_notifications_respect_route_allowlists(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'gateway.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(botx_client, "BotXClient", FakeBotXClient)
    monkeypatch.setattr(chats, "BotXClient", FakeBotXClient)

    bot_id, user_huid = uuid4(), uuid4()
    FakeBotXClient.users = {"user@example.org": {"user_huid": str(user_huid)}}
    integration_token = "ntf_integration-secret"

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add(Bot(id=bot_id, name="test", cts_url="https://cts.example.org", secret_key="bot-secret"))
            await session.flush()
            integration = NotificationIntegration(name="Ops", description="Ops alerts")
            session.add(integration)
            await session.flush()
            session.add(NotificationToken(
                integration_id=integration.id, bot_id=bot_id,
                digest=main.notification_token_digest(integration_token),
                prefix="ntf_inte",
            ))
            session.add(NotificationRoute(
                integration_id=integration.id, bot_id=bot_id, chat_ids=[],
            ))

        headers = {"X-API-Key": integration_token}
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            payload = {"email": "user@example.org", "text": "Allowed"}
            allowed = await client.post("/api/v1/messages", headers=headers, json=payload)
            assert allowed.status_code == 202, allowed.text
            status_url = f"/api/v1/messages/{allowed.json()['job_id']}"
            status = await client.get(status_url, headers=headers)
            assert status.status_code == 200
            assert status.json()["status"] == "pending"
            legacy_headers = {"X-Notification-Token": integration_token}
            assert (await client.get(status_url, headers=legacy_headers)).status_code == 200
            assert (await client.post("/api/v1/messages", headers=legacy_headers, json=payload)).status_code == 202
            assert (await client.get(status_url, headers=legacy_headers | {"X-API-Key": "wrong"})).status_code == 401
            mismatch = await client.post("/api/v1/messages", headers=headers, json={
                "bot_id": str(uuid4()), "email": "user@example.org", "text": "Denied",
            })
            assert mismatch.status_code == 403

        async with sessions.begin() as session:
            route = await session.get(NotificationRoute, (integration.id, bot_id))
            route.chat_ids = [str(uuid4())]

        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            denied = await client.post("/api/v1/messages", headers=headers, json={
                "bot_id": str(bot_id), "email": "user@example.org", "text": "Denied",
            })
            assert denied.status_code == 403
            assert len(FakeBotXClient.created) == 1

            hidden = await client.get(f"/api/v1/messages/{allowed.json()['job_id']}", headers=headers)
            assert hidden.status_code == 404
    finally:
        FakeBotXClient.users, FakeBotXClient.created, FakeBotXClient.failure = {}, [], None
        await engine.dispose()


async def test_personal_notifications_reuse_inbound_chat_until_cts_removes_it(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'chats.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "notification_token", "notification-secret")
    monkeypatch.setattr(chats, "BotXClient", FakeBotXClient)
    monkeypatch.setattr(FakeBotXClient, "created", [])
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(FakeBotXClient, "find_personal_chat", lookup)
    monkeypatch.setattr(FakeBotXClient, "list_chats", AsyncMock(return_value=[]), raising=False)
    bot_id, user_huid, chat_id = uuid4(), uuid4(), uuid4()
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            bot = Bot(id=bot_id, name="BotX", cts_url="https://cts.test", secret_key="bot-secret")
            handler = InternalBot(name="Handler", botx_id=bot_id)
            session.add_all([bot, handler])
            await session.flush()
            session.add(UserGrant(internal_bot_id=handler.id, user_id=str(user_huid)))

        await incoming_message(SimpleNamespace(
            bot=SimpleNamespace(id=bot_id), chat=SimpleNamespace(id=chat_id, type="ChatTypes.PERSONAL_CHAT"),
            sender=SimpleNamespace(huid=user_huid), sync_id=uuid4(), body="Входящее сообщение",
            mentions=SimpleNamespace(contacts=[]), reply=None,
        ), None)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            async def notify():
                response = await client.post("/api/v1/notifications", headers={
                    "X-API-Key": "notification-secret",
                }, json={"bot_id": str(bot_id), "user_huid": str(user_huid), "text": "Уведомление"})
                assert response.status_code == 202, response.text
                return UUID(response.json()["chat_id"])

            assert await notify() == chat_id
            lookup.assert_not_awaited()
            await chats.reconcile_chats(sessions, bot)
            new_chat_id = await notify()
            assert new_chat_id != chat_id and len(FakeBotXClient.created) == 1
            lookup.assert_awaited_once_with(user_huid)

        async with sessions() as session:
            records = {chat.chat_id: chat for chat in await session.scalars(select(Chat))}
            assert not records[chat_id].available and records[new_chat_id].available
            assert records[chat_id].user_huid == records[new_chat_id].user_huid == user_huid
    finally:
        await engine.dispose()


async def test_system_key_routes_notifications_by_bot_or_botx_slug(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    admin = {"X-Admin-Token": "admin-secret"}
    bot_id, other_bot_id, chat_id = uuid4(), uuid4(), uuid4()

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add_all([
                Bot(id=bot_id, name="route", slug="direct", cts_url="https://cts.test", secret_key="bot-secret"),
                Bot(id=other_bot_id, name="other", slug="other", cts_url="https://cts.test", secret_key="bot-secret"),
                NotificationIntegration(name="System", description=""),
            ])
            await session.flush()
            system = await session.scalar(select(NotificationIntegration))
            session.add(NotificationRoute(integration_id=system.id, bot_id=bot_id, chat_ids=[]))
            # Уведомления адресуются только известным личным чатам бота.
            session.add(Chat(bot_id=bot_id, chat_id=chat_id, chat_type="personal", user_huid=uuid4()))
            session.add(InternalBot(
                name="Support", slug="support", botx_id=bot_id,
                accesses=[BotSystemAccess(system_id=system.id, auth_type="none")],
            ))
            system_id = system.id

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            issue_url = f"/api/v1/admin/notification-integrations/{system_id}/tokens"

            # Assignment event keys belong to the whole system and cannot be limited to one route.
            rejected = await client.post(
                issue_url, headers=admin, json={"purpose": "assignment_events", "bot_id": str(bot_id)},
            )
            assert rejected.status_code == 422, rejected.text
            assert (await client.post(
                issue_url, headers=admin, json={"bot_id": str(other_bot_id)},
            )).status_code == 422

            issued = (await client.post(issue_url, headers=admin)).raise_for_status().json()
            assert "bot_id" not in issued and issued["purpose"] == "notification"
            headers = {"X-API-Key": issued["token"]}
            payload = {"chat_id": str(chat_id), "text": "Deploy finished"}
            url = "/api/v1/notifications"
            assert (await client.post(url, headers=headers, json=payload)).status_code == 422
            assert (await client.post(url, headers=headers, json=payload | {
                "bot_slug": "support", "botx_slug": "direct",
            })).status_code == 422
            assert (await client.post(url, headers=headers, json=payload | {
                "botx_slug": "other",
            })).status_code == 403
            assert (await client.post(url, headers=headers, json=payload | {
                "bot_slug": "missing",
            })).status_code == 404
            direct = await client.post(url, headers=headers, json=payload | {"botx_slug": "direct"})
            assert direct.status_code == 202
            async with sessions.begin() as session:
                await session.delete(await session.get(NotificationRoute, (system_id, bot_id)))
            internal = await client.post(url, headers=headers, json=payload | {"bot_slug": "support"})
            assert internal.status_code == 202
            status_url = f"{url}/{internal.json()['job_id']}"
            assert (await client.get(status_url, headers=headers)).status_code == 200
    finally:
        await engine.dispose()


async def test_one_system_routes_to_several_bots(monkeypatch, tmp_path):
    """Одна внешняя система с маршрутами к двум BotX: выбирает бот запрос или токен.

    Оба подключения работают только на отправку (без внутреннего бота) —
    нотификации роутятся напрямую к выбранному BotX.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'routes.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(botx_client, "BotXClient", FakeBotXClient)
    monkeypatch.setattr(chats, "BotXClient", FakeBotXClient)

    alpha_id, beta_id, user_huid = uuid4(), uuid4(), uuid4()
    alpha_chat, foreign_chat = uuid4(), uuid4()
    FakeBotXClient.users = {"user@example.org": {"user_huid": str(user_huid)}}
    system_secret = "ntf_system-wide-secret"
    alpha_secret = "ntf_alpha-route-secret"

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add_all([
                Bot(id=alpha_id, name="Alpha", cts_url="https://cts.test", secret_key="alpha-secret"),
                Bot(id=beta_id, name="Beta", cts_url="https://cts.test", secret_key="beta-secret"),
                NotificationIntegration(name="Ops", description=""),
            ])
            await session.flush()
            system = await session.scalar(select(NotificationIntegration))
            session.add_all([
                # Alpha допускает только чат из allowlist, Beta — любой чат.
                NotificationRoute(integration_id=system.id, bot_id=alpha_id, chat_ids=[str(alpha_chat)]),
                NotificationRoute(integration_id=system.id, bot_id=beta_id, chat_ids=[]),
                NotificationToken(
                    integration_id=system.id, digest=main.notification_token_digest(system_secret),
                    prefix="ntf_system-wide",
                ),
                NotificationToken(
                    integration_id=system.id, bot_id=alpha_id,
                    digest=main.notification_token_digest(alpha_secret), prefix="ntf_alpha",
                ),
                # Уведомления доставляются только в личные чаты: Alpha и Beta
                # общаются каждый со своим пользователем.
                Chat(bot_id=alpha_id, chat_id=alpha_chat, chat_type="personal", user_huid=user_huid),
                Chat(bot_id=beta_id, chat_id=foreign_chat, chat_type="personal", user_huid=uuid4()),
            ])

        system_key = {"X-API-Key": system_secret}
        alpha_key = {"X-API-Key": alpha_secret}
        url = "/api/v1/messages"
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Системный токен без bot_id не знает, какой из двух маршрутов выбрать.
            assert (await client.post(url, headers=system_key, json={
                "chat_id": str(alpha_chat), "text": "no bot",
            })).status_code == 422

            # Явный bot_id выбирает маршрут; allowlist действует только у Alpha.
            assert (await client.post(url, headers=system_key, json={
                "bot_id": str(alpha_id), "chat_id": str(alpha_chat), "text": "to allowlisted chat",
            })).status_code == 202
            assert (await client.post(url, headers=system_key, json={
                "bot_id": str(alpha_id), "chat_id": str(foreign_chat), "text": "outside allowlist",
            })).status_code == 403
            assert (await client.post(url, headers=system_key, json={
                "bot_id": str(beta_id), "chat_id": str(foreign_chat), "text": "Beta has no allowlist",
            })).status_code == 202

            # Токен маршрута Alpha привязан к своему боту и не требует bot_id.
            assert (await client.post(url, headers=alpha_key, json={
                "chat_id": str(alpha_chat), "text": "scoped key",
            })).status_code == 202
            assert (await client.post(url, headers=alpha_key, json={
                "bot_id": str(beta_id), "chat_id": str(foreign_chat), "text": "cross-bot",
            })).status_code == 403

            # Личные уведомления разрешены только через маршрут без allowlist.
            assert (await client.post(url, headers=system_key, json={
                "bot_id": str(alpha_id), "email": "user@example.org", "text": "denied personal",
            })).status_code == 403
            personal = await client.post(url, headers=system_key, json={
                "bot_id": str(beta_id), "email": "user@example.org", "text": "allowed personal",
            })
            assert personal.status_code == 202, personal.text
            assert personal.json()["user_huid"] == str(user_huid)

        async with sessions() as session:
            jobs = (await session.scalars(select(Job).order_by(Job.id))).all()
            routed = [(job.bot_id, job.chat_id) for job in jobs]
        assert routed == [
            (alpha_id, alpha_chat),
            (beta_id, foreign_chat),
            (alpha_id, alpha_chat),
            (beta_id, UUID(personal.json()["chat_id"])),
        ]
    finally:
        FakeBotXClient.users, FakeBotXClient.created, FakeBotXClient.failure = {}, [], None
        await engine.dispose()


async def test_admin_botx_notify_button_sends_personal_message(monkeypatch, tmp_path):
    """Кнопка «Отправить сообщение» на карточке BotX: модалка с почтой и текстом."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'notify.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(main.settings, "notification_token", "")
    monkeypatch.setattr(botx_client, "BotXClient", FakeBotXClient)
    monkeypatch.setattr(chats, "BotXClient", FakeBotXClient)

    bot_id, user_huid = uuid4(), uuid4()
    FakeBotXClient.users = {"user@example.org": {"user_huid": str(user_huid)}}
    admin = {"X-Admin-Token": "admin-secret"}
    url = f"/api/v1/admin/botx/{bot_id}/notify"

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add(Bot(id=bot_id, name="Alpha", cts_url="https://cts.test", secret_key="secret"))

        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.post(url, json={"email": "user@example.org", "text": "hi"})).status_code == 401
            assert (await client.post(url, headers=admin, json={
                "email": "user@example.org", "text": " \n",
            })).status_code == 422
            assert (await client.post(url, headers=admin, json={
                "email": "not-an-email", "text": "hi",
            })).status_code == 422
            assert (await client.post(f"/api/v1/admin/botx/{uuid4()}/notify", headers=admin, json={
                "email": "user@example.org", "text": "hi",
            })).status_code == 404
            assert (await client.post(url, headers=admin, json={
                "email": "missing@example.org", "text": "hi",
            })).status_code == 404

            delivered = await client.post(url, headers=admin, json={
                "email": "user@example.org", "text": "Deployment complete",
            })
            assert delivered.status_code == 202, delivered.text
            body = delivered.json()
            assert body["user_huid"] == str(user_huid)
            assert body["status"] == "pending"
            assert len(FakeBotXClient.created) == 1

        async with sessions() as session:
            job = await session.get(Job, body["job_id"])
            assert job.bot_id == bot_id
            assert job.chat_id == UUID(body["chat_id"])
            assert job.payload == {
                "text": "Deployment complete", "kind": "notification", "user_huid": str(user_huid),
            }
            # Отправка от админа не привязана к токену внешней системы.
            assert job.notification_token_id is None
    finally:
        FakeBotXClient.users, FakeBotXClient.created, FakeBotXClient.failure = {}, [], None
        await engine.dispose()


async def test_run_notifications_go_to_the_author_personal_chat(monkeypatch, tmp_path):
    """run_id адресует автора поручения: уведомление уходит в его личный чат с ботом."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runs.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(botx_client, "BotXClient", FakeBotXClient)
    monkeypatch.setattr(chats, "BotXClient", FakeBotXClient)

    bot_id, source_chat, author, personal_chat, external_run = [uuid4() for _ in range(5)]
    secret = "ntf_run-route-secret"
    FakeBotXClient.personal = {author: personal_chat}

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add_all([
                Bot(id=bot_id, name="Kopatych", cts_url="https://cts.test", secret_key="secret"),
                NotificationIntegration(name="Ops", description=""),
            ])
            await session.flush()
            system = await session.scalar(select(NotificationIntegration))
            session.add_all([
                NotificationRoute(integration_id=system.id, bot_id=bot_id, chat_ids=[]),
                NotificationToken(
                    integration_id=system.id, bot_id=bot_id,
                    digest=main.notification_token_digest(secret), prefix="ntf_run-",
                ),
                # Исходный чат поручения — групповой; уведомление в него не уходит.
                Chat(bot_id=bot_id, chat_id=source_chat, chat_type="group"),
                KopatychRun(
                    internal_bot_id=uuid4(), bot_id=bot_id, external_system_id=system.id,
                    portal_url="https://portal.test/api/v1/integrations/assignments",
                    chat_id=source_chat, sender_id=str(author), source_message_id=uuid4(),
                    run_id=external_run, status="running", delivery_mode="poll",
                ),
            ])

        headers = {"X-API-Key": secret}
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            mismatch = await client.post("/api/v1/messages", headers=headers, json={
                "run_id": str(external_run), "bot_id": str(uuid4()), "text": "hi",
            })
            assert mismatch.status_code == 403
            delivered = await client.post("/api/v1/messages", headers=headers, json={
                "run_id": str(external_run), "text": "Поручение выполнено",
            })
            assert delivered.status_code == 202, delivered.text
            body = delivered.json()
            assert body["user_huid"] == str(author)
            assert body["chat_id"] == str(personal_chat)

        async with sessions() as session:
            job = await session.get(Job, body["job_id"])
            assert job.bot_id == bot_id
            assert job.chat_id == personal_chat  # не групповой чат поручения
            assert job.payload == {
                "text": "Поручение выполнено", "kind": "notification",
                "run_id": str(external_run), "user_huid": str(author),
            }
        # Личный чат переиспользован, новый не создавался.
        assert FakeBotXClient.created == []
    finally:
        FakeBotXClient.users, FakeBotXClient.created, FakeBotXClient.failure = {}, [], None
        FakeBotXClient.personal = {}
        await engine.dispose()


async def test_group_chat_creation_contract(monkeypatch, tmp_path):
    """POST /api/v1/chats: только токен маршрута с внутренним ботом, асинхронно."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'chats-create.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(main.settings, "worker_poll_seconds", 0.01)
    monkeypatch.setattr(botx_client, "BotXClient", FakeBotXClient)
    monkeypatch.setattr(chats, "BotXClient", FakeBotXClient)

    bot_id, handlerless_id, admin_huid, member_huid = uuid4(), uuid4(), uuid4(), uuid4()
    FakeBotXClient.users = {
        "admin@example.org": {"user_huid": str(admin_huid)},
        "member@example.org": {"user_huid": str(member_huid)},
    }
    secret, system_secret = "ntf_chat-route-secret", "ntf_chat-system-secret"
    admin = {"X-Admin-Token": "admin-secret"}

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add_all([
                Bot(id=bot_id, name="Chat bot", cts_url="https://cts.test", secret_key="secret"),
                Bot(id=handlerless_id, name="Send-only", cts_url="https://cts.test", secret_key="secret"),
                NotificationIntegration(name="Ops", description="Chat creation"),
                NotificationIntegration(name="Other", description="No handler bot"),
            ])
            await session.flush()
            system, other = (await session.scalars(
                select(NotificationIntegration).order_by(NotificationIntegration.id)
            )).all()
            session.add_all([
                InternalBot(botx_id=bot_id, name="Chat bot"),
                # Маршрут на BotX без внутреннего бота: создание чата невозможно.
                NotificationRoute(integration_id=other.id, bot_id=handlerless_id, chat_ids=[]),
                NotificationRoute(integration_id=system.id, bot_id=bot_id, chat_ids=[]),
                NotificationToken(
                    integration_id=system.id, digest=main.notification_token_digest(system_secret),
                    prefix="ntf_chat-system",
                ),
                NotificationToken(
                    integration_id=system.id, bot_id=bot_id,
                    digest=main.notification_token_digest(secret), prefix="ntf_chat",
                ),
                NotificationToken(
                    integration_id=other.id, bot_id=handlerless_id,
                    digest=main.notification_token_digest("ntf_handlerless-secret"),
                    prefix="ntf_handlerless",
                ),
            ])

        scoped = {"X-API-Key": secret}
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Только ключ внешней системы: админ и окружение не подходят.
            assert (await client.post("/api/v1/chats", headers=admin, json={
                "chat_name": "Ops", "users": [{"mail": "member@example.org"}],
            })).status_code == 401
            # Системный ключ не привязан к маршруту и не определяет BotX.
            assert (await client.post("/api/v1/chats", headers={"X-API-Key": system_secret}, json={
                "chat_name": "Ops", "bot_id": str(bot_id), "users": [{"mail": "member@example.org"}],
            })).status_code == 422
            # Явный bot_id должен совпадать с маршрутом ключа.
            assert (await client.post("/api/v1/chats", headers=scoped, json={
                "chat_name": "Ops", "bot_id": str(uuid4()), "users": [{"mail": "member@example.org"}],
            })).status_code == 403
            # У BotX нет внутреннего бота — обрабатывать запрос некому.
            assert (await client.post("/api/v1/chats", headers={"X-API-Key": "ntf_handlerless-secret"}, json={
                "chat_name": "Ops", "users": [{"mail": "member@example.org"}],
            })).status_code == 409
            # Валидация тела.
            assert (await client.post("/api/v1/chats", headers=scoped, json={
                "chat_name": "Ops", "users": [],
            })).status_code == 422
            assert (await client.post("/api/v1/chats", headers=scoped, json={
                "chat_name": "Ops", "users": [{"mail": "member@example.org", "role": "boss"}],
            })).status_code == 422
            assert (await client.post("/api/v1/chats", headers=scoped, json={
                "chat_name": "Ops", "users": [
                    {"mail": "member@example.org"},
                    {"mail": "member@example.org", "role": "admin"},
                ],
            })).status_code == 422
            assert FakeBotXClient.created == []

            accepted = await client.post("/api/v1/chats", headers=scoped, json={
                "chat_name": "Ops канал",
                "users": [
                    {"mail": "admin@example.org", "role": "admin"},
                    {"mail": "member@example.org", "role": "user"},
                ],
            })
            assert accepted.status_code == 202, accepted.text
            job_id = accepted.json()["job_id"]
            assert accepted.json()["status"] == "pending"

        send = AsyncMock()
        worker = asyncio.create_task(main.process_jobs(SimpleNamespace(send_message=send)))
        try:
            async with asyncio.timeout(5):
                while True:
                    async with sessions() as session:
                        job = await session.get(Job, job_id)
                        if job.status == "completed":
                            break
                    await asyncio.sleep(0.01)
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

        chat_id = FakeBotXClient.created[0][3]
        assert FakeBotXClient.created == [
            ("Ops канал", "group_chat", (admin_huid, member_huid), chat_id),
        ]
        assert FakeBotXClient.admins == [(chat_id, (admin_huid,))]
        async with sessions() as session:
            chat = await session.scalar(select(Chat).where(Chat.bot_id == bot_id, Chat.chat_id == chat_id))
            assert chat.chat_type == "group" and chat.available
            # Весь JSON запроса сохранён в карточке чата для будущего чтения ботом.
            assert chat.settings["create_request"] == {
                "chat_name": "Ops канал",
                "bot_id": None,
                "users": [
                    {"mail": "admin@example.org", "role": "admin"},
                    {"mail": "member@example.org", "role": "user"},
                ],
            }
            assert chat.settings["create_members"] == [
                {"mail": "admin@example.org", "user_huid": str(admin_huid), "role": "admin"},
                {"mail": "member@example.org", "user_huid": str(member_huid), "role": "user"},
            ]
            job = await session.get(Job, job_id)
            assert job.chat_id == chat_id
            assert job.payload["chat_id"] == str(chat_id)
            assert job.payload["members"] == chat.settings["create_members"]

        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            status = await client.get(f"/api/v1/messages/{job_id}", headers=scoped)
            assert status.status_code == 200
            assert status.json()["status"] == "completed"
            assert status.json()["chat_id"] == str(chat_id)
            # Чужой ключ своей системы не видит задание.
            assert (await client.get(f"/api/v1/messages/{job_id}", headers={
                "X-API-Key": "ntf_handlerless-secret",
            })).status_code == 404
    finally:
        FakeBotXClient.users, FakeBotXClient.created, FakeBotXClient.failure = {}, [], None
        FakeBotXClient.admins, FakeBotXClient.personal = [], {}
        await engine.dispose()


async def test_chat_creation_retries_while_botx_is_unavailable(monkeypatch, tmp_path):
    """Недоступность BotX — повтор с паузой; авторизация — сразу failed."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'chats-retry.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "worker_poll_seconds", 0.01)
    monkeypatch.setattr(botx_client, "BotXClient", FakeBotXClient)
    monkeypatch.setattr(chats, "BotXClient", FakeBotXClient)

    bot_id, user_huid = uuid4(), uuid4()
    FakeBotXClient.users = {"user@example.org": {"user_huid": str(user_huid)}}
    secret = "ntf_retry-route-secret"

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add_all([
                Bot(id=bot_id, name="Chat bot", cts_url="https://cts.test", secret_key="secret"),
                NotificationIntegration(name="Ops", description=""),
            ])
            await session.flush()
            system = await session.scalar(select(NotificationIntegration))
            session.add_all([
                InternalBot(botx_id=bot_id, name="Chat bot"),
                NotificationRoute(integration_id=system.id, bot_id=bot_id, chat_ids=[]),
                NotificationToken(
                    integration_id=system.id, bot_id=bot_id,
                    digest=main.notification_token_digest(secret), prefix="ntf_retry",
                ),
            ])

        headers = {"X-API-Key": secret}
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            accepted = await client.post("/api/v1/chats", headers=headers, json={
                "chat_name": "Ops", "users": [{"mail": "user@example.org", "role": "admin"}],
            })
            assert accepted.status_code == 202
            job_id = accepted.json()["job_id"]

        send = AsyncMock()
        FakeBotXClient.failure = BotXConnectionError("CTS is down")
        worker = asyncio.create_task(main.process_jobs(SimpleNamespace(send_message=send)))
        try:
            # Пока CTS недоступен, задание остаётся в очереди с паузой повтора.
            async with asyncio.timeout(5):
                while True:
                    async with sessions() as session:
                        job = await session.get(Job, job_id)
                        if job.attempts >= 1 and job.status == "pending":
                            break
                    await asyncio.sleep(0.01)
            async with sessions() as session:
                job = await session.get(Job, job_id)
                assert job.retry_at is not None
                assert job.payload["delivery_error"] == "botx_unavailable"
                assert FakeBotXClient.created == []

            # CTS снова доступен: форсируем немедленный повтор — задание доходит.
            FakeBotXClient.failure = None
            async with sessions.begin() as session:
                job = await session.get(Job, job_id)
                job.retry_at = None
            async with asyncio.timeout(5):
                while True:
                    async with sessions() as session:
                        job = await session.get(Job, job_id)
                        if job.status == "completed":
                            break
                    await asyncio.sleep(0.01)
            assert len(FakeBotXClient.created) == 1

            # Отказ авторизации не ретраится: задание сразу failed.
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                rejected = await client.post("/api/v1/chats", headers=headers, json={
                    "chat_name": "Second", "users": [{"mail": "user@example.org"}],
                })
                assert rejected.status_code == 202
                second_id = rejected.json()["job_id"]
            FakeBotXClient.failure = BotXHTTPError("POST", "https://cts.test/api/v3/botx/chats/create", 401, "{}")
            async with asyncio.timeout(5):
                while True:
                    async with sessions() as session:
                        job = await session.get(Job, second_id)
                        if job.status == "failed":
                            break
                    await asyncio.sleep(0.01)
            async with sessions() as session:
                job = await session.get(Job, second_id)
                assert job.attempts == 1  # повтора не было
                assert job.payload["delivery_error"] == "botx_unauthorized"
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
    finally:
        FakeBotXClient.users, FakeBotXClient.created, FakeBotXClient.failure = {}, [], None
        FakeBotXClient.admins, FakeBotXClient.personal = [], {}
        await engine.dispose()


async def test_worker_persists_outcome_when_dispatch_reads_the_session(monkeypatch, tmp_path):
    """Диспетчер читает сессию обработчика, оставляя авто-begin-транзакцию;
    воркер обязан записать результат задания, а не упасть.

    Регрессия: ``_persist`` вызывал ``session.begin()`` на общей сессии с уже
    авто-begin'нутой транзакцией и падал с ``InvalidRequestError``, из-за чего
    задание навсегда оставалось в ``processing`` и воркер рестартил в цикле.
    Теперь у каждой фазы своя сессия, поэтому чтение обработчика не влияет на
    запись результата.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dispatch-reads.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "worker_poll_seconds", 0.01)
    bot_id, chat_id = uuid4(), uuid4()

    async def dispatch_with_session_read(bot_record, bid, cid, payload, session=None):
        # Как _resolve_external_system: чтение в сессии воркера авто-begin'ит
        # транзакцию, которую никто не коммитит.
        await session.scalar(select(NotificationIntegration.id).limit(1))
        return HandlerResult(text="reply")

    monkeypatch.setattr(dispatch, "dispatch_queued_reply", dispatch_with_session_read)
    send = AsyncMock()
    worker = None

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add(Bot(
                id=bot_id, name="test",
                cts_url="https://cts.example.org", secret_key="bot-secret",
            ))
            session.add(InternalBot(botx_id=bot_id, name="test handler"))
            job = Job(bot_id=bot_id, chat_id=chat_id, payload={
                "kind": "message", "text": "hi",
                "sender_id": "user", "message_id": "m-1",
            })
            session.add(job)
            await session.flush()
            job_id = job.id

        worker = asyncio.create_task(main.process_jobs(SimpleNamespace(send_message=send)))
        async with asyncio.timeout(5):
            while True:
                async with sessions() as session:
                    job = await session.get(Job, job_id)
                    if job.status == "completed":
                        break
                if worker.done():
                    await worker  # поверх крах воркера вместо зависания
                await asyncio.sleep(0.01)

        assert send.await_args_list == [call(bot_id=bot_id, chat_id=chat_id, body="reply")]
        async with sessions() as session:
            job = await session.get(Job, job_id)
            assert job.payload["bot_reply"] is True
            assert job.payload["delivery_text"] == "reply"
            assert job.payload["delivery_error"] is None
    finally:
        if worker is not None:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
        await engine.dispose()


async def test_job_handler_cannot_write_through_the_persist_session(monkeypatch, tmp_path):
    """Каждая фаза задания получает свою сессию.

    Незакоммиченная запись обработчика не должна попасть в транзакцию, которая
    сохраняет результат, и не должна откатывать чужие изменения.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'phases.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "worker_poll_seconds", 0.01)
    bot_id, chat_id = uuid4(), uuid4()
    probe_chat_id = uuid4()
    seen = []

    async def probe(execution, session, bot_client, session_factory):
        # Пишем в сессию обработчика и не коммитим.
        session.add(Chat(bot_id=bot_id, chat_id=probe_chat_id, chat_type="group"))
        await session.flush()
        seen.append(execution.job_id)

    monkeypatch.setitem(jobs._HANDLERS, "session_probe", probe)
    send = AsyncMock()
    worker = None

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            job = Job(bot_id=bot_id, chat_id=chat_id, payload={"kind": "session_probe"})
            session.add(job)
            await session.flush()
            job_id = job.id

        worker = asyncio.create_task(main.process_jobs(SimpleNamespace(send_message=send)))
        async with asyncio.timeout(5):
            while True:
                async with sessions() as session:
                    job = await session.get(Job, job_id)
                    if job.status == "completed":
                        break
                if worker.done():
                    await worker
                await asyncio.sleep(0.01)

        assert seen == [job_id]
        async with sessions() as session:
            assert await session.scalar(select(Chat).where(Chat.chat_id == probe_chat_id)) is None
            assert (await session.get(Job, job_id)).status == "completed"
    finally:
        if worker is not None:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
        await engine.dispose()


def test_job_classification_separates_connect_failures_from_lost_replies():
    # Never connected: the request cannot have reached BotX, so retrying is safe.
    connect = botx_client.BotXConnectionError("CTS is unreachable")
    connect.__cause__ = httpx.ConnectTimeout("connect timed out")
    outcome = jobs._classify_failure(connect, 1, None, effect_started=False)
    assert outcome.status == "pending" and outcome.delivery_error == "botx_unavailable"

    # Connected and sent, then the reply was lost: retrying would duplicate the message.
    lost = botx_client.BotXConnectionError("connection lost")
    lost.__cause__ = httpx.ReadTimeout("read timed out")
    outcome = jobs._classify_failure(lost, 1, None, effect_started=True)
    assert outcome.status == "uncertain" and outcome.retry_at is None

    # A bare wait_for timeout cannot tell whether BotX accepted the message either.
    assert jobs._classify_failure(TimeoutError("wait_for"), 1, None, effect_started=True).status == "uncertain"

    # A proxy 5xx after starting a send may hide an accepted operation.
    server = botx_client.BotXHTTPError("POST", "https://cts.example.org", 502, "")
    assert jobs._classify_failure(server, 1, None, effect_started=True).status == "uncertain"
    assert jobs._classify_failure(server, 1, None, effect_started=False).status == "pending"
    denied = botx_client.BotXHTTPError("POST", "https://cts.example.org", 401, "")
    assert jobs._classify_failure(denied, 1, None, effect_started=True).status == "failed"
