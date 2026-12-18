"""Chat history endpoints, user lookup and BotX chat reconciliation."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import ClassVar

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main
from gateway.backend import botx_client, chats
from gateway.backend.botx_client import (
    BotXConnectionError,
    BotXHTTPError,
    BotXResponseError,
    BotXTimeoutError,
)
from gateway.backend.models import (
    Base,
    Bot,
    BotSystemAccess,
    Chat,
    InternalBot,
    KopatychRun,
    Message,
    NotificationIntegration,
    NotificationRoute,
    NotificationToken,
    WorkRequest,
)


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


class FakeBotXClient:
    chats: ClassVar[list] = []
    users: ClassVar[dict] = {}
    error: ClassVar[Exception | None] = None
    created: ClassVar[list] = []
    personal: ClassVar[dict] = {}

    def __init__(self, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def list_chats(self):
        if FakeBotXClient.error:
            raise FakeBotXClient.error
        return FakeBotXClient.chats

    async def find_personal_chat(self, user_huid):
        if FakeBotXClient.error:
            raise FakeBotXClient.error
        return FakeBotXClient.personal.get(user_huid)

    async def create_chat(self, name, chat_type, members):
        if FakeBotXClient.error:
            raise FakeBotXClient.error
        chat_id = uuid.uuid4()
        FakeBotXClient.created.append((name, chat_type, tuple(members), chat_id))
        return chat_id

    async def find_user_by_email(self, email):
        if FakeBotXClient.error:
            raise FakeBotXClient.error
        return FakeBotXClient.users.get(email)

    async def find_user_by_ad(self, login, domain):
        if FakeBotXClient.error:
            raise FakeBotXClient.error
        return FakeBotXClient.users.get(f"{login}@{domain}")


@pytest.fixture
async def api_world(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'chat-api.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(botx_client, "BotXClient", FakeBotXClient)
    monkeypatch.setattr(chats, "BotXClient", FakeBotXClient)
    FakeBotXClient.chats, FakeBotXClient.users = [], {}
    FakeBotXClient.error, FakeBotXClient.created, FakeBotXClient.personal = None, [], {}

    bot_id, chat_id, sender, run_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    token_secret = "ntf_history-secret"
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            bot = Bot(
                id=bot_id, name="Bot", cts_url="https://cts.test", secret_key="secret",
            )
            system = NotificationIntegration(name="Ops", description="")
            session.add_all([bot, system])
            await session.flush()
            internal = InternalBot(
                name="Handler", template_id="echo", botx_id=bot_id,
                groups_enabled=True,
            )
            session.add(internal)
            await session.flush()
            session.add_all([
                Chat(
                    bot_id=bot_id, chat_id=chat_id, chat_type="group",
                    available=True, history_enabled=True,
                ),
                NotificationRoute(
                    integration_id=system.id, bot_id=bot_id, chat_ids=[str(chat_id)],
                ),
                NotificationToken(
                    integration_id=system.id, bot_id=bot_id,
                    digest=main.notification_token_digest(token_secret), prefix="ntf_hist",
                ),
                KopatychRun(
                    request_id=uuid.uuid4(), run_id=run_id, internal_bot_id=internal.id,
                    bot_id=bot_id, external_system_id=system.id,
                    portal_url="https://portal.test", chat_id=chat_id,
                    sender_id=str(sender), source_message_id=uuid.uuid4(),
                    status="running", terminal=False,
                ),
            ])
        async with sessions() as session:
            internal = await session.get(InternalBot, internal.id)
        yield SimpleNamespace(
            engine=engine, sessions=sessions, bot_id=bot_id, chat_id=chat_id,
            sender=sender, run_id=run_id, internal=internal,
            system_id=system.id, token_secret=token_secret,
            headers={"X-API-Key": token_secret},
            admin={"X-Admin-Token": "admin-secret"},
        )
    finally:
        FakeBotXClient.chats, FakeBotXClient.users = [], {}
        FakeBotXClient.error, FakeBotXClient.created, FakeBotXClient.personal = None, [], {}
        await engine.dispose()


def client_for():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test",
    )


async def test_chat_history_requires_a_run_and_the_source_chat(api_world):
    async with client_for() as client:
        url = f"/api/v1/chats/{api_world.chat_id}/messages"
        assert (await client.get(url, params={"run_id": str(api_world.run_id)})).status_code == 401
        assert (await client.get(url, headers=api_world.headers, params={
            "run_id": str(uuid.uuid4()),
        })).status_code == 404
        assert (await client.get(
            f"/api/v1/chats/{uuid.uuid4()}/messages", headers=api_world.headers,
            params={"run_id": str(api_world.run_id)},
        )).status_code == 403
        # Token бота не совпадает с ботом поручения.
        async with api_world.sessions.begin() as session:
            token = await session.scalar(select(NotificationToken))
            token.bot_id = uuid.uuid4()
        assert (await client.get(url, headers=api_world.headers, params={
            "run_id": str(api_world.run_id),
        })).status_code == 403


async def test_chat_history_rejects_unauthorized_and_unavailable_chats(api_world):
    url = f"/api/v1/chats/{api_world.chat_id}/messages"
    params = {"run_id": str(api_world.run_id)}
    async with client_for() as client:
        # Маршрут ограничен другим чатом.
        async with api_world.sessions.begin() as session:
            route = await session.scalar(select(NotificationRoute))
            route.chat_ids = [str(uuid.uuid4())]
        assert (await client.get(url, headers=api_world.headers, params=params)).status_code == 403

        async with api_world.sessions.begin() as session:
            (await session.scalar(select(NotificationRoute))).chat_ids = [str(api_world.chat_id)]
            (await session.scalar(select(Chat))).available = False
        assert (await client.get(url, headers=api_world.headers, params=params)).status_code == 404

        async with api_world.sessions.begin() as session:
            (await session.scalar(select(Chat))).available = True
            (await session.scalar(select(InternalBot))).botx_id = uuid.uuid4()
        assert (await client.get(url, headers=api_world.headers, params=params)).status_code == 403

        from sqlalchemy import delete
        async with api_world.sessions.begin() as session:
            await session.execute(delete(InternalBot))
        assert (await client.get(url, headers=api_world.headers, params=params)).status_code == 403


async def test_chat_history_obeys_history_switches(api_world):
    url = f"/api/v1/chats/{api_world.chat_id}/messages"
    params = {"run_id": str(api_world.run_id)}
    async with client_for() as client:
        async with api_world.sessions.begin() as session:
            (await session.scalar(select(InternalBot))).groups_enabled = False
        assert (await client.get(url, headers=api_world.headers, params=params)).status_code == 403

        async with api_world.sessions.begin() as session:
            chat = await session.scalar(select(Chat))
            chat.chat_type = "personal"
            chat.history_enabled = False
        assert (await client.get(url, headers=api_world.headers, params=params)).status_code == 403

        async with api_world.sessions.begin() as session:
            chat = await session.scalar(select(Chat))
            chat.history_enabled = True
            saved = await session.scalar(select(InternalBot))
            rows = []
            for offset in range(3):
                rows.append(Message(
                    bot_id=api_world.bot_id, chat_id=api_world.chat_id,
                    message_id=f"m-{offset}", sender_id=str(api_world.sender),
                    sender_name="User", direction="incoming", body=f"text {offset}",
                    created_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=offset),
                ))
            session.add_all(rows)
        assert saved

        async with client_for() as client:
            response = await client.get(
                url, headers=api_world.headers, params=params | {"limit": 2},
            )
        assert response.status_code == 200
        body = response.json()
        assert body["chat_id"] == str(api_world.chat_id)
        assert [item["text"] for item in body["messages"]] == ["text 1", "text 2"]


async def test_send_chat_message_checks_body_and_enqueues(api_world):
    url = f"/api/v1/chats/{api_world.chat_id}/messages"
    async with api_world.sessions.begin() as session:
        chat = await session.scalar(select(Chat))
        chat.chat_type = "personal"
        chat.history_enabled = False
    async with client_for() as client:
        mismatch = await client.post(url, headers=api_world.headers, json={
            "text": "hi", "chat_id": str(uuid.uuid4()),
        })
        assert mismatch.status_code == 422
        accepted = await client.post(url, headers=api_world.headers, json={"text": "hi"})
        assert accepted.status_code == 202, accepted.text
        assert accepted.json()["status"] == "pending"


async def test_group_creation_requires_an_allowed_route_and_a_connected_bot(api_world):
    body = {"chat_name": "Ops", "users": [{"mail": "user@example.org"}]}
    async with api_world.sessions.begin() as session:
        route = await session.scalar(select(NotificationRoute))
        route.chat_ids = [str(uuid.uuid4())]
    async with client_for() as client:
        assert (await client.post(
            "/api/v1/chats", headers=api_world.headers, json=body,
        )).status_code == 403

    async with api_world.sessions.begin() as session:
        (await session.scalar(select(NotificationRoute))).chat_ids = []
        (await session.get(Bot, api_world.bot_id)).enabled = False
    async with client_for() as client:
        assert (await client.post(
            "/api/v1/chats", headers=api_world.headers, json=body,
        )).status_code == 404


async def test_user_lookup_validates_the_bot_and_wraps_botx_errors(api_world):
    user = {"user_huid": str(uuid.uuid4()), "email": "user@example.org"}
    FakeBotXClient.users = {"user@example.org": user, "login@corp": user}
    async with client_for() as client:
        assert (await client.post("/api/v1/users/search", headers=api_world.admin, json={
            "email": "user@example.org",
        })).status_code == 422
        assert (await client.post("/api/v1/users/search", headers=api_world.headers, json={
            "bot_id": str(uuid.uuid4()), "email": "user@example.org",
        })).status_code == 403

        # Токен без маршрута и без bot_id в теле.
        async with api_world.sessions.begin() as session:
            await session.execute(
                NotificationToken.__table__.update().values(bot_id=None)
            )
            await session.execute(
                NotificationRoute.__table__.delete()
            )
            session.add(NotificationRoute(
                integration_id=api_world.system_id, bot_id=api_world.bot_id, chat_ids=[],
            ))
        assert (await client.post("/api/v1/users/search", headers=api_world.headers, json={
            "email": "user@example.org",
        })).status_code == 422

        async with api_world.sessions.begin() as session:
            (await session.get(Bot, api_world.bot_id)).enabled = False
        assert (await client.post("/api/v1/users/search", headers=api_world.headers, json={
            "bot_id": str(api_world.bot_id), "email": "user@example.org",
        })).status_code == 404

        async with api_world.sessions.begin() as session:
            (await session.get(Bot, api_world.bot_id)).enabled = True
        found = await client.post("/api/v1/users/search", headers=api_world.headers, json={
            "bot_id": str(api_world.bot_id), "email": "user@example.org",
        })
        assert found.status_code == 200 and found.json()["user"] == user

        by_ad = await client.post("/api/v1/users/search", headers=api_world.headers, json={
            "bot_id": str(api_world.bot_id), "ad_login": "login", "ad_domain": "corp",
        })
        assert by_ad.status_code == 200 and by_ad.json()["user"] == user

        FakeBotXClient.error = BotXConnectionError("down")
        broken = await client.post("/api/v1/users/search", headers=api_world.headers, json={
            "bot_id": str(api_world.bot_id), "email": "user@example.org",
        })
        assert broken.status_code == 502
        FakeBotXClient.error = None


async def test_work_requests_endpoints(api_world, monkeypatch):
    async with api_world.sessions.begin() as session:
        token = await session.scalar(select(NotificationToken))
        token.bot_id = None
        internal = await session.get(InternalBot, api_world.internal.id)
        if not any(link.system_id == api_world.system_id for link in internal.accesses):
            internal.accesses.append(BotSystemAccess(system_id=api_world.system_id, auth_type="none"))
        session.add(WorkRequest(
            integration_id=api_world.system_id, internal_bot_id=api_world.internal.id,
            bot_id=api_world.bot_id, launch_key="launch", external_id="CHG-1",
            status="pending", chat_id=api_world.chat_id,
            parameters={}, members=[], credentials="",
        ))

    async def start(_body, _token):
        return {"status": "pending", "chat_id": None}

    monkeypatch.setattr(
        "gateway.routers.messages.work_requests.start", start,
    )
    async with client_for() as client:
        invalid = await client.post(
            "/api/v1/work-requests", headers=api_world.headers, content=b"{",
        )
        assert invalid.status_code == 422
        accepted = await client.post("/api/v1/work-requests", headers=api_world.headers, json={
            "bot_slug": api_world.internal.slug,
            "launch_key": "launch", "external_id": "CHG-1", "chat_name": "Work",
            "users": [{"mail": "user@example.org"}],
            "credentials": [{
                "source_slug": "portal", "auth_type": "bearer",
                "payload": {"token": "secret"},
            }],
        })
        assert accepted.status_code == 202, accepted.text

        assert (await client.get(
            f"/api/v1/work-requests/{uuid.uuid4()}",
        )).status_code == 401
        assert (await client.get(
            f"/api/v1/work-requests/{uuid.uuid4()}", headers=api_world.headers,
        )).status_code == 404
        async with api_world.sessions() as session:
            work = await session.scalar(select(WorkRequest))
        assert (await client.get(
            f"/api/v1/work-requests/{work.id}", headers=api_world.headers,
        )).status_code == 200

        async with api_world.sessions.begin() as session:
            (await session.scalar(select(WorkRequest))).integration_id = 9999
        assert (await client.get(
            f"/api/v1/work-requests/{work.id}", headers=api_world.headers,
        )).status_code == 404


# --- backend.chats units ---------------------------------------------------


def test_template_chat_settings_strips_runtime_credentials():
    from gateway.backend.a2a_run_token import CHAT_RUN_CREDENTIALS_KEY

    assert chats.template_chat_settings(None) is None
    assert chats.template_chat_settings({CHAT_RUN_CREDENTIALS_KEY: "x", "a": 1}) == {"a": 1}


async def test_lock_chat_only_on_postgres():
    executed = []

    class Session:
        class bind:
            class dialect:
                name = "postgresql"

        async def execute(self, statement, params):
            executed.append((str(statement), params))

    await chats.lock_chat(Session(), uuid.uuid4(), uuid.uuid4())
    assert executed and "pg_advisory_xact_lock" in executed[0][0]

    class Sqlite:
        class bind:
            class dialect:
                name = "sqlite"

        async def execute(self, *_args):  # pragma: no cover - must not run
            raise AssertionError("sqlite should not lock")

    await chats.lock_chat(Sqlite(), uuid.uuid4(), uuid.uuid4())


async def test_record_chat_deactivates_the_previous_personal_chat(api_world):
    user = uuid.uuid4()
    first, second = uuid.uuid4(), uuid.uuid4()
    async with api_world.sessions.begin() as session:
        bot = await session.get(Bot, api_world.bot_id)
        await chats.record_chat(session, bot.id, first, "personal", user_huid=user)
        await chats.record_chat(session, bot.id, second, "personal", user_huid=user)
    async with api_world.sessions() as session:
        rows = (await session.scalars(select(Chat).where(
            Chat.bot_id == api_world.bot_id, Chat.chat_id.in_([first, second]),
        ))).all()
    state = {row.chat_id: row.available for row in rows}
    assert state == {first: False, second: True}
    assert rows[0].history_enabled is True


async def test_personal_chat_for_user_reuses_or_creates(api_world):
    user, existing = uuid.uuid4(), uuid.uuid4()
    async with api_world.sessions.begin() as session:
        session.add(Chat(
            bot_id=api_world.bot_id, chat_id=existing, chat_type="personal",
            user_huid=user, available=True,
        ))
    async with api_world.sessions.begin() as session:
        bot = await session.get(Bot, api_world.bot_id)
        assert await chats.personal_chat_for_user(session, bot, user) == existing
        assert FakeBotXClient.created == []

        new_user = uuid.uuid4()
        created = await chats.personal_chat_for_user(session, bot, new_user)
    assert created == FakeBotXClient.created[0][3]
    async with api_world.sessions() as session:
        chat = await session.scalar(select(Chat).where(
            Chat.bot_id == api_world.bot_id, Chat.chat_id == created,
        ))
    assert chat.chat_type == "personal" and chat.history_enabled is False

    async with api_world.sessions() as session:
        bot = await session.get(Bot, api_world.bot_id)
        found_user = uuid.uuid4()
        FakeBotXClient.personal = {found_user: existing}
        assert await chats.personal_chat_for_user(session, bot, found_user) == existing


async def test_reconcile_chats_updates_availability(api_world):
    known = uuid.uuid4()
    removed = uuid.uuid4()
    personal = uuid.uuid4()
    async with api_world.sessions.begin() as session:
        session.add_all([
            Chat(bot_id=api_world.bot_id, chat_id=known, chat_type="group", available=False),
            Chat(bot_id=api_world.bot_id, chat_id=removed, chat_type="group", available=True),
            Chat(bot_id=api_world.bot_id, chat_id=personal, chat_type="personal", available=False),
        ])
    FakeBotXClient.chats = [
        {"group_chat_id": str(known)}, {"group_chat_id": str(personal)},
    ]
    async with api_world.sessions() as session:
        bot = await session.get(Bot, api_world.bot_id)
    await chats.reconcile_chats(api_world.sessions, bot)
    async with api_world.sessions() as session:
        rows = (await session.scalars(select(Chat).where(
            Chat.bot_id == api_world.bot_id, Chat.chat_id.in_([known, removed, personal]),
        ))).all()
    state = {row.chat_id: row.available for row in rows}
    assert state == {known: True, removed: False, personal: False}


async def test_reconcile_chats_rejects_malformed_remote_ids(api_world):
    FakeBotXClient.chats = [{"group_chat_id": "not-a-uuid"}]
    async with api_world.sessions() as session:
        bot = await session.get(Bot, api_world.bot_id)
    with pytest.raises(BotXResponseError):
        await chats.reconcile_chats(api_world.sessions, bot)

    FakeBotXClient.chats = [{"wrong": "shape"}]
    with pytest.raises(BotXResponseError):
        await chats.reconcile_chats(api_world.sessions, bot)


@pytest.mark.parametrize("change", ["disabled", "revision", "missing"])
async def test_reconcile_chats_stops_when_the_bot_changed(api_world, change):
    chat_id = uuid.uuid4()
    async with api_world.sessions.begin() as session:
        session.add(Chat(bot_id=api_world.bot_id, chat_id=chat_id, available=True))
    async with api_world.sessions() as session:
        bot = await session.get(Bot, api_world.bot_id)
    FakeBotXClient.chats = [{"group_chat_id": str(chat_id)}]
    async with api_world.sessions.begin() as session:
        current = await session.get(Bot, api_world.bot_id)
        if change == "disabled":
            current.enabled = False
        elif change == "revision":
            current.credential_revision += 1
        else:
            await session.delete(current)
    await chats.reconcile_chats(api_world.sessions, bot)
    if change == "missing":
        return
    async with api_world.sessions() as session:
        assert (await session.scalar(select(Chat).where(
            Chat.chat_id == chat_id,
        ))).available is True


async def test_reconcile_loop_maps_every_error(api_world, monkeypatch):
    extra = [uuid.uuid4() for _ in range(4)]
    async with api_world.sessions.begin() as session:
        for bot_id in extra:
            session.add(Bot(
                id=bot_id, name="Bot", cts_url="https://cts.test", secret_key="secret",
            ))
            await session.flush()
            session.add(Chat(bot_id=bot_id, chat_id=uuid.uuid4()))

    sleeps = {"n": 0}

    async def sleep(_delay):
        sleeps["n"] += 1
        if sleeps["n"] > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(chats.asyncio, "sleep", sleep)
    outcomes = []
    monkeypatch.setattr(chats.metrics, "chat_reconcile", outcomes.append)

    calls = {"n": 0}
    errors = [
        BotXHTTPError("GET", "https://cts.test", 401, "no"),
        BotXHTTPError("GET", "https://cts.test", 500, "boom"),
        BotXConnectionError("down"),
        BotXTimeoutError("slow"),
        RuntimeError("unexpected"),
    ]

    async def reconcile(_factory, _bot):
        calls["n"] += 1
        raise errors[calls["n"] - 1]

    monkeypatch.setattr(chats, "reconcile_chats", reconcile)
    with pytest.raises(asyncio.CancelledError):
        await chats.reconcile_bot_chats_periodically(api_world.sessions)
    assert outcomes == [
        "rejected", "http_error", "transient", "transient", "unexpected",
    ]
    assert calls["n"] == len(errors)


async def test_reconcile_loop_reports_a_load_failure(api_world, monkeypatch):
    sleeps = {"n": 0}

    async def sleep(_delay):
        sleeps["n"] += 1
        if sleeps["n"] > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(chats.asyncio, "sleep", sleep)
    outcomes = []
    monkeypatch.setattr(chats.metrics, "chat_reconcile", outcomes.append)

    class Broken:
        def __call__(self):
            raise RuntimeError("db down")

    with pytest.raises(asyncio.CancelledError):
        await chats.reconcile_bot_chats_periodically(Broken())
    assert outcomes == ["load_failed"]
