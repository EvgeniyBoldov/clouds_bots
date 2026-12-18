import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main
from gateway.backend import http_clients, integrations
from gateway.backend.connectors import RestConnector
from gateway.backend.models import (
    Base,
    Bot,
    Chat,
    InternalBot,
    Job,
    NotificationIntegration,
    NotificationRoute,
    NotificationToken,
    UserGrant,
)
from gateway.bots import base
from gateway.bots.base import BaseBot, command, register_template
from gateway.runtime import dispatch as dispatch_module


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


@pytest.fixture
async def gateway_client(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'gateway.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        cursor.close()

    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://test",
            headers={"X-Admin-Token": "admin-secret"},
        ) as client:
            yield client, sessions
    finally:
        await engine.dispose()


@pytest.mark.parametrize("target", ["internal", "botx", "system", "route", "route_replacement"])
async def test_delete_cascades(gateway_client, target):
    client, sessions = gateway_client
    bot_id, chat_id = uuid4(), uuid4()
    async with sessions.begin() as session:
        bot = Bot(id=bot_id, name="BotX")
        system = NotificationIntegration(name="System", description="Notifications")
        session.add_all([bot, system])
        await session.flush()
        handler = InternalBot(name="Handler", botx_id=bot_id, external_system_id=system.id)
        chat = Chat(bot_id=bot_id, chat_id=chat_id)
        session.add_all([handler, chat, NotificationRoute(integration_id=system.id, bot_id=bot_id)])
        await session.flush()
        grant = UserGrant(internal_bot_id=handler.id, user_id="user")
        session.add(grant)

    system_url = f"/api/v1/admin/notification-integrations/{system.id}"
    route_url = f"{system_url}/routes/{bot_id}"
    scoped = await client.post(f"{system_url}/tokens", json={"bot_id": str(bot_id)})
    global_key = await client.post(f"{system_url}/tokens")
    assert scoped.status_code == global_key.status_code == 201
    token_id = scoped.json()["id"]
    async with sessions.begin() as session:
        job = Job(bot_id=bot_id, chat_id=chat_id, payload={}, notification_token_id=token_id)
        session.add(job)

    if target == "route_replacement":
        response = await client.put(system_url, json={"name": "System", "description": "Notifications", "routes": []})
        assert response.status_code == 200, response.text
    else:
        urls = {
            "internal": f"/api/v1/admin/internal-bots/{handler.id}",
            "botx": f"/api/v1/admin/botx/{bot_id}",
            "system": system_url,
            "route": route_url,
        }
        response = await client.delete(urls[target])
        assert response.status_code == 204, response.text

    async with sessions() as session:
        assert (await session.get(Bot, bot_id) is None) == (target == "botx")
        assert (await session.get(Chat, chat.id) is None) == (target == "botx")
        assert (await session.get(UserGrant, grant.id) is None) == (target == "internal")
        assert (await session.get(NotificationIntegration, system.id) is None) == (target == "system")
        assert (await session.get(NotificationToken, global_key.json()["id"]) is None) == (target == "system")
        assert (await session.get(NotificationRoute, (system.id, bot_id)) is not None) == (target == "internal")
        assert (await session.get(NotificationToken, token_id) is not None) == (target == "internal")
        assert (await session.get(Job, job.id)).notification_token_id == (token_id if target == "internal" else None)
        remaining_handler = await session.get(InternalBot, handler.id)
        if target == "internal":
            assert remaining_handler is None
        else:
            assert remaining_handler.botx_id == (None if target == "botx" else bot_id)
            assert remaining_handler.external_system_id == (None if target == "system" else system.id)

    if target in {"route", "route_replacement"}:
        assert (await client.put(route_url, json={"chat_ids": []})).status_code == 200
        response = await client.post(
            "/api/v1/notifications",
            headers={"X-API-Key": scoped.json()["token"]},
            json={"chat_id": str(chat_id), "text": "test"},
        )
        assert response.status_code == 401


@pytest.mark.parametrize("endpoint", ["http://status.example.org:8080", "https://status.example.org"])
async def test_template_requests_use_only_the_linked_external_system(gateway_client, monkeypatch, endpoint):
    client, sessions = gateway_client
    systems_url = "/api/v1/admin/notification-integrations"
    payload = {
        "name": "Status service",
        "description": "Status information",
        "outbound_url": f"{endpoint}/api?format=json",
    }
    created = await client.post(systems_url, json=payload)
    assert created.status_code == 201, created.text
    system_id = created.json()["id"]
    system_url = f"{systems_url}/{system_id}"
    issued = await client.post(f"{system_url}/tokens")
    assert issued.status_code == 201, issued.text
    assert issued.json()["token"] != "external-secret"

    # An older admin client can still edit the description without touching credentials.
    legacy_payload = {"name": payload["name"], "description": "Updated status information"}
    assert (await client.put(system_url, json=legacy_payload)).status_code == 200
    listed = await client.get(systems_url)
    assert "external-secret" not in listed.text
    assert "outbound_token_set" not in listed.json()[0]
    assert listed.json()[0]["routes"] == []

    requests = []

    def external_api(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "running"})

    def external_client(**kwargs):
        return httpx.AsyncClient(**kwargs, transport=httpx.MockTransport(external_api))

    monkeypatch.setattr(integrations, "httpx", SimpleNamespace(
        URL=httpx.URL, Headers=httpx.Headers,
    ))
    monkeypatch.setattr(http_clients, "get_client", external_client)
    monkeypatch.setattr(base, "TEMPLATE_REGISTRY", base.TEMPLATE_REGISTRY.copy())

    @register_template("test-external", name="Test external system")
    class StatusBot(BaseBot):
        @command("/status")
        async def status(self, request):
            if request.external_system is None:
                return "unlinked"
            response = await request.external_system.request("GET", params={"check": "status"})
            return response.json()["status"]

    bots_url = "/api/v1/admin/internal-bots"
    bot_payload = {"name": "Status bot", "template_id": "test-external"}
    bot_response = await client.post(bots_url, json={
        **bot_payload, "external_system_id": system_id,
        "accesses": [dict(system_id=system_id, auth_type="api_key", token="external-secret")],
    })
    assert bot_response.status_code == 201, bot_response.text
    assert bot_response.json()["external_system_id"] == system_id
    bot_id = UUID(bot_response.json()["id"])
    bot_url = f"{bots_url}/{bot_id}"

    async def run_dispatch():
        async with sessions() as session:
            bot = await session.get(InternalBot, bot_id)
        return await dispatch_module.dispatch_queued_message(
            bot, uuid4(), uuid4(), {"sender_id": "user", "message_id": "1", "text": "/status"},
        )

    assert await run_dispatch() == "running"
    assert str(requests[0].url) == f"{endpoint}/api?format=json&check=status"
    assert requests[0].headers["X-API-Key"] == "external-secret"
    assert "Authorization" not in requests[0].headers
    basic = dict(system_id=system_id, auth_type="basic")
    assert (await client.put(bot_url, json=bot_payload | {"accesses": [basic]})).status_code == 422
    basic["token"] = "user:pass word"
    (await client.put(bot_url, json=bot_payload | {"accesses": [basic]})).raise_for_status()
    assert await run_dispatch() == "running"
    assert requests[-1].headers["Authorization"] == "Basic " + base64.b64encode(b"user:pass word").decode()
    assert "X-API-Key" not in requests[-1].headers
    assert (await client.put(bot_url, json=bot_payload)).json()["external_system_id"] == system_id
    assert (await client.put(bot_url, json={**bot_payload, "external_system_id": None})).status_code == 200
    assert await run_dispatch() == "unlinked"
    assert len(requests) == 2


async def test_connection_check_uses_saved_host_and_port(gateway_client, monkeypatch):
    client, _ = gateway_client
    systems_url = "/api/v1/admin/notification-integrations"
    payload = {"name": "Remote", "description": "Remote API"}
    for address in (
        "ftp://remote.example.org",
        "http://username:password@remote.example.org",
        "http://remote.example.org/api#fragment",
        "http://remote.example.org:0",
    ):
        response = await client.post(systems_url, json={**payload, "outbound_url": address})
        assert response.status_code == 422
    assert (await client.post(systems_url, json={
        **payload, "outbound_auth_type": "bearer",
    })).status_code == 422

    response = await client.post(systems_url, json=payload)
    system_url = f"{systems_url}/{response.json()['id']}"
    check_url = f"{system_url}/check"
    assert (await client.post(check_url)).status_code == 409
    writer = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
    connect = AsyncMock(return_value=(None, writer))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    assert (await client.post(check_url, headers={"X-Admin-Token": "invalid"})).status_code == 401
    for address, port in (
        ("http://remote.example.org/api", 80),
        ("https://remote.example.org/api", 443),
        ("https://remote.example.org:8443/api", 8443),
        ("http://remote.example.org:8080/api", 8080),
    ):
        response = await client.put(system_url, json={**payload, "outbound_url": address})
        assert response.status_code == 200, response.text
        connect.reset_mock()
        assert (await client.post(check_url)).json() == {"status": "ok", "port": port}
        connect.assert_awaited_once_with("remote.example.org", port)
    assert writer.close.call_count == writer.wait_closed.await_count == 4

    connect.side_effect = OSError
    response = await client.post(check_url)
    assert response.status_code == 502 and "8080" in response.json()["detail"]
    connect.side_effect = TimeoutError
    assert (await client.post(check_url)).status_code == 504


async def test_inherited_rest_command_resolves_its_slug_on_every_dispatch(gateway_client, monkeypatch):
    client, sessions = gateway_client
    systems_url = "/api/v1/admin/notification-integrations"
    payload = {"name": "Status", "description": "Status API", "slug": "status-api", "protocol": "rest"}
    requests = []

    def external_api(request):
        requests.append(request)
        return httpx.Response(200, json={"status": "ok"})

    def external_client(**kwargs):
        return httpx.AsyncClient(**kwargs, transport=httpx.MockTransport(external_api))

    monkeypatch.setattr(integrations, "httpx", SimpleNamespace(
        URL=httpx.URL, Headers=httpx.Headers,
    ))
    monkeypatch.setattr(http_clients, "get_client", external_client)
    monkeypatch.setattr(base, "TEMPLATE_REGISTRY", base.TEMPLATE_REGISTRY.copy())

    class StatusConnector(RestConnector):
        async def get_status(self):
            response = await self.request("GET", "status/", params={"check": "detail"})
            return response.json()["status"]

    class StatusCommands(BaseBot):
        @command("/status", "Check status", external_system="status-api")
        async def status(self, request):
            return await StatusConnector(request.require_external_system()).get_status()

    @register_template("test-status-api", name="Status example")
    class StatusBot(StatusCommands):
        pass

    bots_url = "/api/v1/admin/internal-bots"
    created_bot = await client.post(bots_url, json={"name": "Status", "template_id": "test-status-api"})
    bot_id = UUID(created_bot.raise_for_status().json()["id"])
    catalog = (await client.get("/api/v1/admin/bot-templates")).raise_for_status().json()
    template = next(item for item in catalog if item["id"] == "test-status-api")
    assert template["commands"] == [
        {"name": "/clear", "description": "Очистить историю этого чата на платформе"},
        {"name": "/status", "description": "Check status", "external_system": "status-api", "protocol": "rest"},
        {"name": "/summary", "description": "Составить сводку группового чата"},
    ]
    async with sessions() as session:
        bot = await session.get(InternalBot, bot_id)

    async def run_dispatch():
        return await dispatch_module.dispatch_queued_message(
            bot, uuid4(), uuid4(), {"sender_id": "user", "message_id": "1", "text": "/STATUS args"},
        )

    assert "не настроена" in await run_dispatch()
    created = await client.post(systems_url, json=payload)
    system_url = f"{systems_url}/{created.raise_for_status().json()['id']}"
    assert "не настроена" in await run_dispatch()
    assert not requests
    assert (await client.post(systems_url, json=payload)).status_code == 409

    a2a = payload | {"protocol": "a2a", "outbound_url": "https://status.example.org/tasks"}
    assert (await client.put(system_url, json=a2a)).status_code == 200
    assert "не настроена" in await run_dispatch()

    first = payload | {
        "outbound_url": "https://status.example.org/api/v1?format=json",
    }
    assert (await client.put(system_url, json=first)).status_code == 200
    assert "не настроена" in await run_dispatch()

    async def authorize(token):
        access = dict(system_id=created.json()["id"], auth_type="bearer", token=token)
        (await client.put(f"{bots_url}/{bot_id}", json={
            "name": "Status", "template_id": "test-status-api", "accesses": [access],
        })).raise_for_status()

    await authorize("first-secret")
    assert await run_dispatch() == "ok"
    assert str(requests[-1].url) == "https://status.example.org/api/v1/status/?format=json&check=detail"
    assert requests[-1].headers["Authorization"] == "Bearer first-secret"

    second = first | {"outbound_url": "https://new.example.org/api"}
    await authorize("rotated-secret")
    # Слаг можно сменить при редактировании; команды, привязанные к старому
    # слагу, перестают находить систему, пока слаг не вернут.
    assert (await client.put(system_url, json=second | {"slug": "renamed"})).status_code == 200
    assert "не настроена" in await run_dispatch()
    assert (await client.put(system_url, json=second)).status_code == 200
    assert await run_dispatch() == "ok"
    assert str(requests[-1].url) == "https://new.example.org/api/status/?check=detail"
    assert requests[-1].headers["Authorization"] == "Bearer rotated-secret"
    assert "rotated-secret" not in (await client.get(systems_url)).text


@pytest.mark.parametrize("path", ["https://another.example.org/status", "//another.example.org", "../status", "%2e%2e/status"])
async def test_rest_connector_rejects_paths_outside_the_configured_api(path):
    connector = RestConnector(integrations.ExternalSystem(1, "REST", "https://server.test/api", "none", None))
    with pytest.raises(ValueError, match="relative REST path"):
        await connector.request("GET", path)


async def test_integration_slug_can_be_renamed_on_edit(gateway_client):
    """Слаг системы меняется при редактировании; занятый слаг отклоняется."""
    client, _sessions = gateway_client
    payload = {"name": "Ops", "description": "Alerts", "slug": "ops-old", "protocol": "rest"}
    created = (await client.post("/api/v1/admin/notification-integrations", json=payload)).raise_for_status()
    system_id = created.json()["id"]

    renamed = (await client.put(
        f"/api/v1/admin/notification-integrations/{system_id}", json=payload | {"slug": "ops-new"},
    )).raise_for_status()
    assert renamed.status_code == 200
    listed = (await client.get("/api/v1/admin/notification-integrations")).raise_for_status().json()
    system = next(item for item in listed if item["id"] == system_id)
    assert system["slug"] == "ops-new"

    other = {"name": "Second", "description": "Another", "slug": "taken", "protocol": "rest"}
    assert (await client.post("/api/v1/admin/notification-integrations", json=other)).status_code == 201
    conflict = await client.put(
        f"/api/v1/admin/notification-integrations/{system_id}", json=payload | {"slug": "taken"},
    )
    assert conflict.status_code == 409


async def test_one_external_system_holds_several_a2a_agents(gateway_client):
    """У одной системы A2A может быть несколько исполнителей с уникальными слагами."""
    client, _sessions = gateway_client
    system = {"name": "Почемучка", "description": "Поручения", "slug": "pochemuchka",
              "protocol": "a2a", "outbound_url": "https://portal.test/api/v1/a2a/tasks",
              }
    created = (await client.post("/api/v1/admin/notification-integrations", json=system)).raise_for_status()
    system_id = created.json()["id"]
    agents_url = f"/api/v1/admin/notification-integrations/{system_id}/a2a-agents"

    for slug, name in (("knowledge", "Знания"), ("reports", "Отчёты")):
        response = await client.post(agents_url, json={
            "name": name, "description": "Исполнитель поручений", "slug": slug,
        })
        assert response.status_code == 201, response.text

    duplicate = await client.post(agents_url, json={
        "name": "Ещё", "description": "Совпадающий слаг", "slug": "knowledge",
    })
    assert duplicate.status_code == 409

    listed = (await client.get("/api/v1/admin/notification-integrations")).raise_for_status().json()
    row = next(item for item in listed if item["id"] == system_id)
    assert sorted(target["slug"] for target in row["a2a_agents"]) == ["knowledge", "reports"]


async def test_delivery_journal_filters_before_pagination(gateway_client):
    client, sessions = gateway_client
    bot_id, chat_id = uuid4(), uuid4()
    async with sessions.begin() as session:
        session.add(Bot(id=bot_id, name="BotX"))
        await session.flush()
        older = Job(bot_id=bot_id, chat_id=chat_id, status="failed", payload={"kind": "notification"})
        newer = Job(bot_id=bot_id, chat_id=chat_id, status="completed", payload={"kind": "notification"})
        session.add_all([older, newer])
        await session.flush()

    url = f"/api/v1/admin/botx/{bot_id}/logs"
    page = (await client.get(url, params={"limit": 1})).raise_for_status()
    assert page.headers["X-Request-ID"]
    assert page.json()["next_before_id"] == newer.id
    for params in ({"status": "failed", "kind": "notification"}, {"reference": str(older.id)}):
        filtered = (await client.get(url, params={"limit": 1, **params})).raise_for_status().json()
        assert [entry["job_id"] for entry in filtered["entries"]] == [older.id]
        assert filtered["next_before_id"] is None
    assert (await client.get(url, params={"reference": str(chat_id)})).raise_for_status().json()["entries"]
    assert (await client.get(url, params={"since": "2026-01-02T00:00:00Z", "until": "2026-01-01T00:00:00Z"})).status_code == 422


async def test_http_diagnostics_use_head_and_hide_credentials(gateway_client, monkeypatch):
    client, sessions = gateway_client
    async with sessions.begin() as session:
        system = NotificationIntegration(
            name="System", description="HTTP check", outbound_url="https://example.test/private?q=secret-param",
        )
        session.add(system)
        await session.flush()

    async def head(self, url, *, headers, timeout=None):
        assert headers == {}
        assert url.host == "example.test"
        assert timeout == 5
        return httpx.Response(401)

    monkeypatch.setattr(httpx.AsyncClient, "head", head)
    request = await client.post(f"/api/v1/admin/notification-integrations/{system.id}/check-http")
    assert request.raise_for_status().json()["status"] == "unavailable"
    request_id = request.headers["X-Request-ID"]
    journal = (await client.get("/api/v1/admin/http-activity", params={
        "service": "external_check", "reference": request_id,
    })).raise_for_status()
    assert "fixture-secret" not in journal.text and "secret-param" not in journal.text and "private" not in journal.text
    entry, = journal.json()["entries"]
    assert (entry["method"], entry["http_status"], entry["parent_id"]) == ("HEAD", 401, request_id)


async def test_admin_integration_routes_and_tokens_report_missing_rows(gateway_client):
    client, _sessions = gateway_client
    root = "/api/v1/admin/notification-integrations"
    system = {
        "name": "Portal", "description": "A2A", "slug": "portal", "protocol": "a2a",
        "outbound_url": "https://portal.test/api/v1/a2a/tasks",
    }
    system_id = (await client.post(root, json=system)).raise_for_status().json()["id"]
    agents = f"{root}/{system_id}/a2a-agents"
    missing = 9_999_999

    assert (await client.put(f"{root}/{missing}", json=system)).status_code == 404
    assert (await client.patch(f"{root}/{missing}/access-token", json={
        "outbound_auth_type": "none",
    })).status_code == 404
    assert (await client.delete(f"{root}/{missing}")).status_code == 404
    assert (await client.post(f"{root}/{missing}/check")).status_code == 404
    assert (await client.post(f"{root}/{missing}/check-http")).status_code == 404
    assert (await client.get(f"{root}/{missing}/logs")).status_code == 404

    assert (await client.put(f"{agents}/{missing}", json={
        "name": "Agent", "description": "Desc", "slug": "agent",
    })).status_code == 404
    assert (await client.delete(f"{agents}/{missing}")).status_code == 404

    agent_id = (await client.post(agents, json={
        "name": "Agent", "description": "Desc", "slug": "agent",
    })).raise_for_status().json()["id"]
    assert (await client.delete(f"{agents}/{agent_id}")).status_code == 204
    assert (await client.delete(f"{agents}/{agent_id}")).status_code == 404

    assert (await client.patch(f"{root}/{system_id}/access-token", json={
        "outbound_auth_type": "bearer", "outbound_token": "rotated",
    })).status_code == 404

    bot_id = uuid4()
    async with _sessions.begin() as session:
        session.add(Bot(id=bot_id, name="BotX"))
    route_url = f"{root}/{system_id}/routes/{bot_id}"
    assert (await client.put(f"{root}/{missing}/routes/{bot_id}", json={
        "chat_ids": [],
    })).status_code == 404
    assert (await client.put(f"{root}/{system_id}/routes/{uuid4()}", json={
        "chat_ids": [],
    })).status_code == 404
    assert (await client.put(route_url, json={"chat_ids": [str(uuid4())]})).status_code == 200
    assert (await client.delete(f"{root}/{missing}/routes/{bot_id}")).status_code == 404
    assert (await client.delete(route_url)).status_code == 204
    assert (await client.delete(route_url)).status_code == 204

    assert (await client.post(f"{root}/{missing}/tokens")).status_code == 404
    token_id = (await client.post(f"{root}/{system_id}/tokens")).raise_for_status().json()["id"]
    assert (await client.delete(f"{root}/{missing}/tokens/{token_id}")).status_code == 404
    other_id = (await client.post(root, json={
        "name": "Other", "description": "Other", "slug": "other", "protocol": "rest",
    })).raise_for_status().json()["id"]
    assert (await client.delete(f"{root}/{other_id}/tokens/{token_id}")).status_code == 404
    assert (await client.delete(f"{root}/{system_id}/tokens/{token_id}")).status_code == 204
    assert (await client.delete(f"{root}/{system_id}/tokens/{token_id}")).status_code == 204


async def test_bot_scoped_access(gateway_client):
    client, sessions = gateway_client
    systems = "/api/v1/admin/notification-integrations"
    bots = "/api/v1/admin/internal-bots"
    system = dict(name="Portal", description="Tasks", protocol="a2a", slug="portal",
                  outbound_url="https://portal.example/api/v1/a2a/tasks")
    system_id = (await client.post(systems, json=system)).raise_for_status().json()["id"]
    ids = []
    for token in ("secret-A", "secret-B"):
        payload = dict(name="Bot", template_id="echo", external_system_id=system_id, a2a_confirmation_enabled=True,
                       accesses=[dict(system_id=system_id, auth_type="bearer", token=token)])
        response = (await client.post(bots, json=payload)).raise_for_status()
        assert token not in response.text
        ids.append(UUID(response.json()["id"]))
    url = f"{bots}/{ids[0]}/accesses"
    api_key = dict(system_id=system_id, auth_type="api_key", auth_header_name="X-Portal-Key", token="portal-key")
    rejected = await client.patch(url, json={"accesses": [api_key | {"auth_header_name": "Host"}]})
    assert rejected.status_code == 422 and "portal-key" not in rejected.text
    assert (await client.patch(url, json={"accesses": [api_key]})).status_code == 204
    assert (await client.patch(url, json={"accesses": [{
        "system_id": system_id, "auth_type": "api_key", "token": "rotated-key",
    }]})).status_code == 204
    async with sessions() as session:
        row = await session.get(NotificationIntegration, system_id)
        assert (await integrations.bot_connection(session, row, ids[0])).auth_headers() == {
            "X-Portal-Key": "rotated-key",
        }
    assert (await client.patch(url, json={"accesses": [{
        "system_id": system_id, "auth_type": "bearer", "token": "secret-A",
    }]})).status_code == 204
    async with sessions() as session:
        row = await session.get(NotificationIntegration, system_id)
        for bot_id, token in zip(ids, ("secret-A", "secret-B")):
            connection = await integrations.bot_connection(session, row, bot_id)
            assert connection.auth_headers() == {"Authorization": f"Bearer {token}"}
        assert await integrations.bot_connection(session, row, uuid4()) is None
    response = await client.patch(f"{bots}/{ids[0]}/accesses", json={
        "accesses": [dict(system_id=system_id, auth_type="bearer", enabled=False)],
    })
    assert response.status_code == 204
    records = (await client.get(bots)).raise_for_status().json()
    updated = next(row for row in records if row["id"] == str(ids[0]))
    assert updated["external_system_id"] == system_id
    assert updated["template_id"] == "echo" and updated["a2a_confirmation_enabled"] is True
    async with sessions() as session:
        row = await session.get(NotificationIntegration, system_id)
        assert await integrations.bot_connection(session, row, ids[0]) is None
        assert (await integrations.bot_connection(session, row, ids[1])).token == "secret-B"
