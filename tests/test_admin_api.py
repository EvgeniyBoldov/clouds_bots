"""Admin API: BotX connections, bot templates and user grants."""
import uuid
from types import SimpleNamespace
from typing import ClassVar

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main
from gateway.backend import botx_client
from gateway.backend.bot import account_provider
from gateway.backend.models import Base, Bot, Chat, InternalBot, UserGrant
from gateway.services import identity as identity_service


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


class FakeBotXClient:
    """Minimal BotX client used by admin endpoints that talk to CTS."""

    chats: ClassVar[list] = []
    user: dict | None = None
    error: Exception | None = None
    calls: ClassVar[list] = []
    personal_chat_id: uuid.UUID | None = None

    def __init__(self, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def list_chats(self):
        FakeBotXClient.calls.append(("list_chats",))
        if FakeBotXClient.error is not None:
            raise FakeBotXClient.error
        return FakeBotXClient.chats

    async def find_user_by_email(self, email):
        FakeBotXClient.calls.append(("find_user_by_email", email))
        if FakeBotXClient.error is not None:
            raise FakeBotXClient.error
        return FakeBotXClient.user

    async def find_user_by_ad(self, login, domain):
        FakeBotXClient.calls.append(("find_user_by_ad", login, domain))
        if FakeBotXClient.error is not None:
            raise FakeBotXClient.error
        return FakeBotXClient.user

    async def find_user_by_huid(self, huid):
        FakeBotXClient.calls.append(("find_user_by_huid", huid))
        if FakeBotXClient.error is not None:
            raise FakeBotXClient.error
        return FakeBotXClient.user


@pytest.fixture(autouse=True)
def reset_fake_client():
    FakeBotXClient.chats = []
    FakeBotXClient.user = None
    FakeBotXClient.error = None
    FakeBotXClient.calls = []
    FakeBotXClient.personal_chat_id = None
    yield
    FakeBotXClient.chats = []
    FakeBotXClient.user = None
    FakeBotXClient.error = None
    FakeBotXClient.calls = []
    FakeBotXClient.personal_chat_id = None


@pytest.fixture
async def admin_world(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'admin.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(botx_client, "BotXClient", FakeBotXClient)

    bot_id, chat_id, user_huid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions.begin() as session:
        session.add(Bot(id=bot_id, name="BotX", cts_url="https://cts.test", secret_key="bot-secret"))
        await session.flush()
        internal = InternalBot(name="Handler", template_id="echo", botx_id=bot_id)
        session.add(internal)
    async with sessions() as session:
        internal = await session.scalar(select(InternalBot))
    yield SimpleNamespace(
        engine=engine, sessions=sessions, bot_id=bot_id, chat_id=chat_id,
        user_huid=user_huid, internal=internal,
    )
    await engine.dispose()


def admin(**headers):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        headers={"X-Admin-Token": "admin-secret"} | headers,
    )


async def test_grants_preview_resolves_huid_directly(admin_world):
    huid = uuid.uuid4()
    async with admin() as client:
        response = await client.post("/api/v1/admin/grants/resolve", json={
            "internal_bot_id": str(admin_world.internal.id),
            "identity_type": "huid",
            "identity": str(huid),
        })
        assert response.status_code == 200, response.text
        assert response.json() == {"user_huid": str(huid), "display_name": None}


async def test_grants_preview_resolves_email_through_botx(admin_world):
    user = uuid.uuid4()
    FakeBotXClient.user = {"user_huid": str(user), "name": "  Иван Петров  "}
    async with admin() as client:
        response = await client.post("/api/v1/admin/grants/resolve", json={
            "bot_id": str(admin_world.bot_id),
            "identity_type": "email",
            "identity": "ivan@example.org",
        })
        assert response.status_code == 200, response.text
        assert response.json() == {"user_huid": str(user), "display_name": "Иван Петров"}
    assert FakeBotXClient.calls == [("find_user_by_email", "ivan@example.org")]


async def test_grants_preview_resolves_ad_login(admin_world):
    user = uuid.uuid4()
    FakeBotXClient.user = {"user_huid": str(user), "full_name": "Пётр"}
    async with admin() as client:
        response = await client.post("/api/v1/admin/grants/resolve", json={
            "internal_bot_id": str(admin_world.internal.id),
            "identity_type": "ad",
            "identity": "  p.petrov  ",
            "ad_domain": " corp ",
        })
        assert response.status_code == 200, response.text
        assert response.json() == {"user_huid": str(user), "display_name": "Пётр"}
    assert FakeBotXClient.calls == [("find_user_by_ad", "p.petrov", "corp")]


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({"internal_bot_id": None, "bot_id": None, "identity_type": "huid",
          "identity": str(uuid.uuid4())}, 422),
        ({"internal_bot_id": str(uuid.uuid4()), "identity_type": "huid", "identity": str(uuid.uuid4())}, 404),
        ({"identity_type": "huid", "identity": "   "}, 422),
        ({"identity_type": "huid", "identity": "not-a-uuid"}, 422),
        ({"identity_type": "ad", "identity": "login"}, 422),
        ({"identity_type": "huid", "identity": str(uuid.uuid4()), "ad_domain": "corp"}, 422),
        ({"identity_type": "email", "identity": "no-at-sign"}, 422),
        ({"identity_type": "email", "identity": "a b@example.org"}, 422),
    ],
)
async def test_grants_preview_rejects_invalid_requests(admin_world, payload, status):
    body = {"internal_bot_id": str(admin_world.internal.id), **payload}
    async with admin() as client:
        response = await client.post("/api/v1/admin/grants/resolve", json=body)
        assert response.status_code == status, response.text


async def test_grants_preview_requires_a_connected_bot_for_email(admin_world):
    async with admin_world.sessions.begin() as session:
        bot = await session.get(Bot, admin_world.bot_id)
        bot.secret_key = None
    async with admin() as client:
        response = await client.post("/api/v1/admin/grants/resolve", json={
            "internal_bot_id": str(admin_world.internal.id),
            "identity_type": "email",
            "identity": "ivan@example.org",
        })
        assert response.status_code == 422
        assert "Link a connected BotX" in response.json()["detail"]


async def test_grants_preview_reports_unknown_and_broken_botx_users(admin_world):
    async with admin() as client:
        FakeBotXClient.user = None
        missing = await client.post("/api/v1/admin/grants/resolve", json={
            "internal_bot_id": str(admin_world.internal.id),
            "identity_type": "email",
            "identity": "nobody@example.org",
        })
        assert missing.status_code == 404

        FakeBotXClient.user = {"name": "No huid"}
        malformed = await client.post("/api/v1/admin/grants/resolve", json={
            "internal_bot_id": str(admin_world.internal.id),
            "identity_type": "email",
            "identity": "broken@example.org",
        })
        assert malformed.status_code == 502

        FakeBotXClient.error = botx_client.BotXConnectionError("unreachable")
        unreachable = await client.post("/api/v1/admin/grants/resolve", json={
            "internal_bot_id": str(admin_world.internal.id),
            "identity_type": "email",
            "identity": "ivan@example.org",
        })
        assert unreachable.status_code == 502

        FakeBotXClient.error = TimeoutError()
        timeout = await client.post("/api/v1/admin/grants/resolve", json={
            "internal_bot_id": str(admin_world.internal.id),
            "identity_type": "email",
            "identity": "ivan@example.org",
        })
        assert timeout.status_code == 502


async def test_create_grant_is_idempotent_and_rejects_a_changed_user(admin_world):
    huid = uuid.uuid4()
    body = {
        "internal_bot_id": str(admin_world.internal.id),
        "identity_type": "huid",
        "identity": str(huid),
        "resolved_huid": str(huid),
    }
    async with admin() as client:
        created = await client.post("/api/v1/admin/grants", json=body)
        assert created.status_code == 200, created.text
        assert created.json()["status"] == "granted"
        grant_id = created.json()["grant"]["id"]

        repeated = await client.post("/api/v1/admin/grants", json=body)
        assert repeated.status_code == 200
        assert repeated.json()["grant"]["id"] == grant_id

        mismatch = await client.post("/api/v1/admin/grants", json=body | {
            "resolved_huid": str(uuid.uuid4()),
        })
        assert mismatch.status_code == 409
        assert "Пользователь изменился" in mismatch.json()["detail"]

        listed = await client.get("/api/v1/admin/grants")
        assert [item["id"] for item in listed.json()] == [grant_id]
        assert listed.json()[0]["user_huid"] == str(huid)

        removed = await client.delete(f"/api/v1/admin/grants/{grant_id}")
        assert removed.status_code == 204
        assert (await client.get("/api/v1/admin/grants")).json() == []
        assert (await client.delete(f"/api/v1/admin/grants/{grant_id}")).status_code == 404


async def test_create_grant_stores_directory_profile(admin_world):
    user = uuid.uuid4()
    FakeBotXClient.user = {"user_huid": str(user), "name": "Иван"}
    async with admin() as client:
        response = await client.post("/api/v1/admin/grants", json={
            "internal_bot_id": str(admin_world.internal.id),
            "identity_type": "email",
            "identity": "ivan@example.org",
        })
        assert response.status_code == 200, response.text
        assert response.json()["grant"]["display_name"] == "Иван"
        listed = (await client.get("/api/v1/admin/grants")).raise_for_status().json()
        assert listed[0]["display_name"] == "Иван"
    async with admin_world.sessions() as session:
        grant = await session.scalar(select(UserGrant))
    assert grant.user_id == str(user)
    assert grant.identity_value == "ivan@example.org"
    assert grant.identity_type == "email"


async def test_grant_by_huid_fetches_profile_without_changing_the_grant_identity(admin_world):
    user = uuid.uuid4()
    FakeBotXClient.user = {"user_huid": str(user), "public_name": "Иван Петров", "email": "ivan@example.org"}
    async with admin() as client:
        response = (await client.post("/api/v1/admin/grants", json={
            "internal_bot_id": str(admin_world.internal.id),
            "identity_type": "huid",
            "identity": str(user),
        })).raise_for_status()
        grant = response.json()["grant"]
        assert grant["display_name"] == "Иван Петров"
        assert grant["email"] == "ivan@example.org"
        assert grant["user_huid"] == grant["identity"] == str(user)
    assert FakeBotXClient.calls == [("find_user_by_huid", user)]


async def test_chat_settings_create_and_update(admin_world):
    chat_id = uuid.uuid4()
    async with admin() as client:
        assert (await client.put("/api/v1/admin/chats", json={
            "bot_id": str(uuid.uuid4()), "chat_id": str(chat_id),
        })).status_code == 404

        created = await client.put("/api/v1/admin/chats", json={
            "bot_id": str(admin_world.bot_id), "chat_id": str(chat_id),
            "history_enabled": False, "handler_name": "summary",
        })
        assert created.status_code == 200 and created.json() == {"status": "updated"}

        updated = await client.put("/api/v1/admin/chats", json={
            "bot_id": str(admin_world.bot_id), "chat_id": str(chat_id),
            "history_enabled": True,
        })
        assert updated.status_code == 200
    async with admin_world.sessions() as session:
        chat = await session.scalar(select(Chat))
    assert chat.chat_type == "group"
    assert chat.history_enabled is True
    assert chat.handler_name is None


async def test_botx_listing_shows_linked_internal_bot(admin_world):
    async with admin() as client:
        bots = (await client.get("/api/v1/admin/bots")).json()
        assert [item["bot_id"] for item in bots] == [str(admin_world.bot_id)]
        listed = (await client.get("/api/v1/admin/botx")).json()
        assert listed[0]["internal_bot_id"] == str(admin_world.internal.id)
        assert listed[0]["internal_bot_name"] == "Handler"
        catalog = (await client.get("/api/v1/admin/bot-templates")).json()
        assert any(item["id"] == "echo" for item in catalog)


async def test_botx_check_reports_chat_count_and_errors(admin_world):
    async with admin() as client:
        assert (await client.post(f"/api/v1/admin/botx/{uuid.uuid4()}/check")).status_code == 404

        FakeBotXClient.chats = [{"group_chat_id": str(uuid.uuid4())}] * 3
        ok = await client.post(f"/api/v1/admin/botx/{admin_world.bot_id}/check")
        assert ok.status_code == 200 and ok.json() == {"status": "ok", "chat_count": 3}

        FakeBotXClient.error = TimeoutError()
        assert (await client.post(f"/api/v1/admin/botx/{admin_world.bot_id}/check")).status_code == 504

        FakeBotXClient.error = botx_client.BotXConnectionError("down")
        assert (await client.post(f"/api/v1/admin/botx/{admin_world.bot_id}/check")).status_code == 502

        for code in (401, 403, 429, 500):
            FakeBotXClient.error = botx_client.BotXHTTPError("GET", "https://cts", code, "err")
            expected = 503 if code == 429 else 502
            assert (await client.post(f"/api/v1/admin/botx/{admin_world.bot_id}/check")).status_code == expected

        FakeBotXClient.error = botx_client.BotXClientError("other")
        assert (await client.post(f"/api/v1/admin/botx/{admin_world.bot_id}/check")).status_code == 502


async def test_botx_check_rejects_a_disabled_connection(admin_world):
    async with admin_world.sessions.begin() as session:
        (await session.get(Bot, admin_world.bot_id)).enabled = False
    async with admin() as client:
        assert (await client.post(f"/api/v1/admin/botx/{admin_world.bot_id}/check")).status_code == 409


async def test_create_bot_registers_a_new_connection_and_rejects_duplicates(admin_world):
    new_bot = uuid.uuid4()
    body = {
        "bot_id": str(new_bot), "cts_url": "https://cts.test", "secret_key": "new-secret",
        "name": "Новый", "template_id": "echo",
    }
    async with admin() as client:
        assert (await client.post("/api/v1/admin/bots", json=body | {
            "template_id": "unknown-template",
        })).status_code == 422
        created = await client.post("/api/v1/admin/bots", json=body)
        assert created.status_code == 201, created.text
        assert created.json()["bot_id"] == str(new_bot)
        assert created.json()["template_id"] == "echo"

        duplicate = await client.post("/api/v1/admin/bots", json=body)
        assert duplicate.status_code == 409

        no_template = await client.post("/api/v1/admin/botx", json={
            "bot_id": str(uuid.uuid4()), "cts_url": "https://cts.test",
            "secret_key": "s", "name": "Raw",
        })
        assert no_template.status_code == 201
        # /admin/botx has no template field, so the default template is stored.
        assert no_template.json()["template_id"] == "echo"
    async with admin_world.sessions() as session:
        bots = {row.id for row in await session.scalars(select(Bot))}
        internals = (await session.scalars(select(InternalBot))).all()
    assert new_bot in bots
    assert any(row.botx_id == new_bot and row.template_id == "echo" for row in internals)


async def test_create_bot_completes_an_incomplete_existing_record(admin_world):
    incomplete = uuid.uuid4()
    async with admin_world.sessions.begin() as session:
        session.add(Bot(id=incomplete, name="old", enabled=False, credential_revision=3))
    async with admin() as client:
        response = await client.post("/api/v1/admin/bots", json={
            "bot_id": str(incomplete), "cts_url": "https://cts.test",
            "secret_key": "secret", "name": "renamed", "template_id": "kopatych",
        })
        assert response.status_code == 201, response.text
    assert response.json()["name"] == "renamed"
    assert response.json()["credential_revision"] == 4
    assert response.json()["enabled"] is True


async def test_bot_template_can_be_changed_only_to_a_known_template(admin_world):
    async with admin() as client:
        unknown = await client.patch(f"/api/v1/admin/bots/{admin_world.bot_id}", json={
            "template_id": "unknown",
        })
        assert unknown.status_code == 422
        missing = await client.patch(f"/api/v1/admin/bots/{uuid.uuid4()}", json={
            "template_id": "echo",
        })
        assert missing.status_code == 404
        changed = await client.patch(f"/api/v1/admin/bots/{admin_world.bot_id}", json={
            "template_id": "kopatych",
        })
        assert changed.status_code == 200 and changed.json()["template_id"] == "kopatych"
    async with admin_world.sessions() as session:
        internal = await session.get(InternalBot, admin_world.internal.id)
    assert internal.template_id == "kopatych"


async def test_botx_secret_key_update_bumps_revision_only_on_change(admin_world):
    async with admin() as client:
        assert (await client.patch(f"/api/v1/admin/botx/{uuid.uuid4()}/secret-key", json={
            "secret_key": "secret",
        })).status_code == 404
        assert (await client.patch(f"/api/v1/admin/botx/{admin_world.bot_id}/secret-key", json={
            "secret_key": "   ",
        })).status_code == 422

        same = await client.patch(f"/api/v1/admin/botx/{admin_world.bot_id}/secret-key", json={
            "secret_key": "bot-secret",
        })
        assert same.status_code == 204

    async with admin_world.sessions() as session:
        before = (await session.get(Bot, admin_world.bot_id)).credential_revision

    async with admin() as client:
        changed = await client.patch(f"/api/v1/admin/botx/{admin_world.bot_id}/secret-key", json={
            "secret_key": "rotated-secret",
        })
        assert changed.status_code == 204

    async with admin_world.sessions() as session:
        record = await session.get(Bot, admin_world.bot_id)
    assert record.secret_key == "rotated-secret"
    assert record.credential_revision == before + 1
    assert any(account.id == admin_world.bot_id for account in account_provider.iter_bot_accounts())


async def test_botx_update_changes_credentials_and_binding(admin_world):
    async with admin_world.sessions.begin() as session:
        session.add(InternalBot(name="Other", template_id="echo"))
    async with admin_world.sessions() as session:
        other_internal_id = (await session.scalar(select(InternalBot.id).where(InternalBot.name == "Other")))

    async with admin() as client:
        assert (await client.put(f"/api/v1/admin/botx/{admin_world.bot_id}", json={
            "name": "   ",
        })).status_code == 422
        assert (await client.put(f"/api/v1/admin/botx/{admin_world.bot_id}", json={
            "name": "bad\x00name",
        })).status_code == 422
        assert (await client.put(f"/api/v1/admin/botx/{admin_world.bot_id}", json={
            "name": "New", "secret_key": "  ",
        })).status_code == 422
        assert (await client.put(f"/api/v1/admin/botx/{uuid.uuid4()}", json={
            "name": "New",
        })).status_code == 404

        updated = await client.put(f"/api/v1/admin/botx/{admin_world.bot_id}", json={
            "name": "New", "cts_url": "https://other.test", "secret_key": "rotated",
        })
        assert updated.status_code == 200, updated.text
        assert updated.json()["name"] == "New"

        rebound = await client.put(f"/api/v1/admin/botx/{admin_world.bot_id}", json={
            "name": "New", "internal_bot_id": str(other_internal_id),
        })
        assert rebound.status_code == 200

        cleared = await client.put(f"/api/v1/admin/botx/{admin_world.bot_id}", json={
            "name": "New", "internal_bot_id": None,
        })
        assert cleared.status_code == 200

        assert (await client.put(f"/api/v1/admin/botx/{admin_world.bot_id}", json={
            "name": "New", "internal_bot_id": str(uuid.uuid4()),
        })).status_code == 404

    async with admin_world.sessions() as session:
        record = await session.get(Bot, admin_world.bot_id)
        previous = await session.get(InternalBot, admin_world.internal.id)
    assert record.cts_url == "https://other.test/"
    assert record.secret_key == "rotated"
    assert record.credential_revision >= 2
    assert previous.botx_id is None


async def test_botx_handler_rebinding_rejects_a_bot_of_another_connection(admin_world):
    async with admin() as client:
        assert (await client.put(f"/api/v1/admin/botx/{uuid.uuid4()}/handler", json={
            "internal_bot_id": None,
        })).status_code == 404
        bound = await client.put(f"/api/v1/admin/botx/{admin_world.bot_id}/handler", json={
            "internal_bot_id": str(admin_world.internal.id),
        })
        assert bound.status_code == 200
        assert bound.json() == {"internal_bot_id": str(admin_world.internal.id)}

    blocked = uuid.uuid4()
    async with admin_world.sessions.begin() as session:
        session.add(Bot(id=blocked, name="other", cts_url="https://cts.test"))
        await session.flush()
        session.add(InternalBot(name="Busy", template_id="echo", botx_id=blocked))
    async with admin_world.sessions() as session:
        busy_id = await session.scalar(select(InternalBot.id).where(InternalBot.name == "Busy"))

    async with admin() as client:
        conflict = await client.put(f"/api/v1/admin/botx/{admin_world.bot_id}/handler", json={
            "internal_bot_id": str(busy_id),
        })
        assert conflict.status_code == 409


async def test_botx_can_be_deleted(admin_world):
    async with admin() as client:
        assert (await client.delete(f"/api/v1/admin/botx/{uuid.uuid4()}")).status_code == 404
        assert (await client.delete(f"/api/v1/admin/botx/{admin_world.bot_id}")).status_code == 204

    async with admin_world.sessions() as session:
        assert await session.get(Bot, admin_world.bot_id) is None


async def test_botx_delivery_logs_require_a_known_connection(admin_world):
    async with admin() as client:
        assert (await client.get(f"/api/v1/admin/botx/{uuid.uuid4()}/logs")).status_code == 404
        response = await client.get(f"/api/v1/admin/botx/{admin_world.bot_id}/logs")
        assert response.status_code == 200, response.text
        assert isinstance(response.json(), dict)


async def test_services_bot_accounts_skip_incomplete_records(admin_world):
    valid = uuid.uuid4()
    async with admin_world.sessions.begin() as session:
        session.add_all([
            Bot(id=valid, name="valid", cts_url="https://cts.test", secret_key="s"),
            Bot(id=uuid.uuid4(), name="disabled", enabled=False, cts_url="https://cts.test", secret_key="s"),
            Bot(id=uuid.uuid4(), name="no-key", cts_url="https://cts.test"),
        ])
    from gateway.services.bots import load_accounts

    async with admin_world.sessions() as session:
        accounts = await load_accounts(session)
    ids = [account.id for account in accounts]
    assert set(ids) == {admin_world.bot_id, valid}
    assert next(account for account in accounts if account.id == valid).secret_key == "s"


async def test_identity_service_wraps_botx_user_lookups(admin_world):
    user = {"user_huid": str(uuid.uuid4())}
    FakeBotXClient.user = user
    async with admin_world.sessions() as session:
        bot = await session.get(Bot, admin_world.bot_id)
        assert await identity_service.resolve_botx_user_by_email(bot, "a@example.org") == user
        assert await identity_service.resolve_botx_user_by_ad(bot, "login", "corp") == user
    assert identity_service.botx_user_huid(user) == uuid.UUID(user["user_huid"])
    with pytest.raises(HTTPException):
        identity_service.botx_user_huid({})

    from gateway.services.bots import validate_botx_secret_key
    validate_botx_secret_key("secret")
    with pytest.raises(HTTPException):
        validate_botx_secret_key("  ")
    with pytest.raises(HTTPException):
        validate_botx_secret_key("bad\x00key")
