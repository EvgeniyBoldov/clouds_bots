"""Validation and diagnostics for external-system connections."""
import ssl
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main
from gateway.backend.models import (
    Base,
    Bot,
    ExternalA2AAgent,
    NotificationIntegration,
    NotificationRoute,
)
from gateway.schemas import (
    ExternalA2ARequest,
    IntegrationTokenRequest,
    NotificationIntegrationRequest,
    NotificationRouteInput,
)
from gateway.services import integrations


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


@pytest.fixture
async def systems(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'integrations.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "secret_encryption_key", Fernet.generate_key().decode())
    bot_id = uuid.uuid4()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions.begin() as session:
        session.add(Bot(id=bot_id, name="Bot"))
    try:
        yield SimpleNamespace(engine=engine, sessions=sessions, bot_id=bot_id)
    finally:
        await engine.dispose()


def a2a_system() -> NotificationIntegration:
    return NotificationIntegration(
        name="Portal", description="", slug="portal", protocol="a2a",
        outbound_url="https://portal.test/api/v1/a2a/tasks",
        outbound_auth_type="bearer", outbound_token="token",
        a2a_source="clouds:express",
    )


def agent(slug: str, name: str = "Agent") -> ExternalA2ARequest:
    return ExternalA2ARequest(name=name, description="Desc", slug=slug)


def system_request(**overrides) -> NotificationIntegrationRequest:
    body = {"name": "System", "description": "Desc", "slug": "system", "protocol": "rest"}
    body.update(overrides)
    return NotificationIntegrationRequest.model_validate(body)


async def test_save_external_agent_validates_system_target_and_protocol(systems):
    with pytest.raises(HTTPException) as missing:
        await integrations.save_external_a2a_agent(9999, agent("one"))
    assert missing.value.status_code == 404

    system = a2a_system()
    other = NotificationIntegration(name="Other", description="", slug="other", protocol="rest")
    async with systems.sessions.begin() as session:
        session.add_all([system, other])
    system_id, other_id = system.id, other.id

    saved = await integrations.save_external_a2a_agent(system_id, agent("one"))
    assert saved["slug"] == "one"

    with pytest.raises(HTTPException) as missing_target:
        await integrations.save_external_a2a_agent(system_id, agent("two"), 9999)
    assert missing_target.value.status_code == 404

    with pytest.raises(HTTPException) as moved:
        await integrations.save_external_a2a_agent(other_id, agent("two"), saved["id"])
    assert moved.value.status_code == 404

    with pytest.raises(HTTPException) as no_a2a:
        await integrations.save_external_a2a_agent(other_id, agent("two"))
    assert no_a2a.value.status_code == 422

    with pytest.raises(HTTPException) as conflict:
        await integrations.save_external_a2a_agent(system_id, agent("one", "Other"))
    assert conflict.value.status_code == 409


async def test_save_external_agent_update_keeps_its_own_slug(systems):
    system = a2a_system()
    async with systems.sessions.begin() as session:
        session.add(system)
    first = await integrations.save_external_a2a_agent(system.id, agent("one"))
    second = await integrations.save_external_a2a_agent(system.id, agent("two"))
    # Keeping the same slug on the same target is not a conflict.
    updated = await integrations.save_external_a2a_agent(
        system.id, agent("two", "Renamed"), second["id"],
    )
    assert updated["name"] == "Renamed"
    # A legacy own endpoint is dropped because the system owns the connection.
    async with systems.sessions.begin() as session:
        row = await session.get(ExternalA2AAgent, first["id"])
        row.endpoint, row.token, row.a2a_source = "https://old.test", "old", "x:y"
    await integrations.save_external_a2a_agent(system.id, agent("one"), first["id"])
    async with systems.sessions() as session:
        row = await session.get(ExternalA2AAgent, first["id"])
    assert row.endpoint is None and row.token is None and row.a2a_source is None


async def test_issue_notification_token_requires_a_scoped_route(systems):
    async with systems.sessions.begin() as session:
        system = a2a_system()
        session.add(system)
        await session.flush()
        with pytest.raises(HTTPException) as missing:
            await integrations.issue_notification_token(
                session, system.id, IntegrationTokenRequest(bot_id=systems.bot_id),
            )
        assert missing.value.status_code == 404

        session.add(NotificationRoute(
            integration_id=system.id, bot_id=systems.bot_id, chat_ids=[],
        ))
        await session.flush()
        issued = await integrations.issue_notification_token(
            session, system.id, IntegrationTokenRequest(bot_id=systems.bot_id),
        )
    assert issued["token"].startswith("ntf_") and issued["bot_id"] == systems.bot_id


async def test_replace_routes_validates_members_and_reconciles(systems):
    async with systems.sessions.begin() as session:
        system = a2a_system()
        session.add(system)
        await session.flush()
        bot_id = systems.bot_id
        with pytest.raises(HTTPException) as duplicate:
            await integrations.replace_notification_routes(session, system.id, [
                NotificationRouteInput(bot_id=bot_id), NotificationRouteInput(bot_id=bot_id),
            ])
        assert duplicate.value.status_code == 422

        with pytest.raises(HTTPException) as unknown:
            await integrations.replace_notification_routes(session, system.id, [
                NotificationRouteInput(bot_id=uuid.uuid4()),
            ])
        assert unknown.value.status_code == 404

        chat_id = uuid.uuid4()
        await integrations.replace_notification_routes(session, system.id, [
            NotificationRouteInput(bot_id=bot_id, chat_ids=[chat_id, chat_id]),
        ])
        route = await session.get(NotificationRoute, (system.id, bot_id))
        assert route.chat_ids == [str(chat_id)]

        # An update without chat_ids keeps the existing allowlist.
        await integrations.replace_notification_routes(session, system.id, [
            NotificationRouteInput(bot_id=bot_id),
        ])
        assert route.chat_ids == [str(chat_id)]

        await integrations.replace_notification_routes(session, system.id, [])
        assert (await session.scalars(select(NotificationRoute))).all() == []


@pytest.mark.parametrize(
    ("auth_type", "token", "expected"),
    [
        ("none", None, None),
        ("bearer", "secret", "secret"),
        ("api_key", "secret", "secret"),
    ],
)
def test_validate_outbound_credentials_accepts_valid_tokens(auth_type, token, expected):
    from pydantic import SecretStr

    value = SecretStr(token) if token is not None else None
    assert integrations.validate_outbound_credentials(auth_type, value) == expected


@pytest.mark.parametrize(
    ("auth_type", "token", "message"),
    [
        ("none", "secret", "Токен не нужен"),
        ("bearer", None, "Укажите учётные данные"),
        ("bearer", "", "Укажите учётные данные"),
        ("bearer", "a b", "печатные ASCII"),
        ("basic", "only-login", "логин"),
    ],
)
def test_validate_outbound_credentials_rejects_bad_values(auth_type, token, message):
    from pydantic import SecretStr

    value = SecretStr(token) if token is not None else None
    with pytest.raises(HTTPException) as failure:
        integrations.validate_outbound_credentials(auth_type, value)
    assert failure.value.status_code == 422
    assert message in failure.value.detail


def test_update_outbound_settings_handles_each_field():
    row = NotificationIntegration(name="System", description="", outbound_auth_type="none")
    integrations.update_outbound_settings(row, system_request(
        outbound_url="https://api.test", outbound_auth_type="bearer",
        outbound_token="token", verify_tls=False, a2a_source="clouds:express",
        a2a_confirmation_enabled=True, a2a_input_enabled=True,
    ))
    assert row.outbound_url == "https://api.test/"
    assert row.outbound_auth_type == "bearer" and row.outbound_token == "token"
    assert row.verify_tls is False
    assert row.a2a_source == "clouds:express"
    assert row.a2a_confirmation_enabled is True and row.a2a_input_enabled is True

    # Switching to "none" clears the token without requiring one.
    integrations.update_outbound_settings(row, system_request(outbound_auth_type="none"))
    assert row.outbound_auth_type == "none" and row.outbound_token is None

    row.outbound_auth_type = "bearer"
    row.outbound_token = None
    with pytest.raises(HTTPException) as missing:
        integrations.update_outbound_settings(row, system_request(outbound_auth_type="bearer"))
    assert missing.value.status_code == 422

    # Explicitly clearing a URL is supported.
    integrations.update_outbound_settings(row, system_request(
        outbound_auth_type="none", outbound_url=None,
    ))
    assert row.outbound_url is None


def test_validate_a2a_connection_rejects_bad_paths():
    row = NotificationIntegration(
        name="System", description="", slug="system", protocol="a2a",
        outbound_url="https://portal.test/api?token=secret",
        outbound_auth_type="none",
    )
    with pytest.raises(HTTPException) as invalid:
        integrations.validate_a2a_connection(row)
    assert invalid.value.status_code == 422

    row.outbound_url = "https://portal.test/api/v1/integrations/assignments"
    with pytest.raises(HTTPException) as incomplete:
        integrations.validate_a2a_connection(row, validate_path=True)
    assert incomplete.value.status_code == 422 and "a2a/tasks" in incomplete.value.detail


async def test_save_system_connection_validates_required_pairs(systems):
    async with systems.sessions.begin() as session:
        row = NotificationIntegration(name="System", description="")
        session.add(row)
        await session.flush()

        with pytest.raises(HTTPException) as pair:
            await integrations.save_system_connection(session, row, system_request(protocol=None))
        assert pair.value.status_code == 422

        without_auth = NotificationIntegrationRequest.model_validate({
            "name": "System", "description": "Desc", "slug": "fresh", "protocol": "a2a",
            "outbound_url": "https://portal.test/api/v1/a2a/tasks",
        })
        with pytest.raises(HTTPException) as auth:
            await integrations.save_system_connection(session, row, without_auth)
        assert auth.value.status_code == 422

        switch = NotificationIntegration(
            name="A2A", description="", slug="a2a", protocol="a2a",
            outbound_url="https://portal.test/api/v1/a2a/tasks",
            outbound_auth_type="bearer", outbound_token="token",
        )
        session.add(switch)
        await session.flush()
        session.add(ExternalA2AAgent(
            integration_id=switch.id, name="Agent", description="", slug="agent",
        ))
        await session.flush()
        switch_id = switch.id

    # A failed switch rolls back, so the next attempt still sees an A2A system.
    async with systems.sessions() as session:
        switch = await session.get(NotificationIntegration, switch_id)
        with pytest.raises(HTTPException) as agents:
            await integrations.save_system_connection(session, switch, system_request(
                slug="a2a", protocol="rest", outbound_auth_type="none",
            ))
        assert agents.value.status_code == 409
        await session.rollback()

    async with systems.sessions.begin() as session:
        switch = await session.get(NotificationIntegration, switch_id)
        await integrations.save_system_connection(session, switch, system_request(
            slug="a2a", protocol="rest", outbound_auth_type="none", delete_a2a_agents=True,
        ))
    async with systems.sessions() as session:
        assert (await session.scalars(select(ExternalA2AAgent))).all() == []


async def test_save_system_connection_maps_a_slug_conflict(monkeypatch):
    row = NotificationIntegration(name="System", description="", slug="one", protocol="rest")
    session = SimpleNamespace(flush=AsyncMock(side_effect=IntegrityError("x", {}, Exception())))
    with pytest.raises(HTTPException) as conflict:
        await integrations.save_system_connection(
            session, row, system_request(slug="two", outbound_auth_type="none"),
        )
    assert conflict.value.status_code == 409


@pytest.mark.parametrize(
    ("error", "status"),
    [(TimeoutError(), 504), (OSError("down"), 502)],
)
async def test_check_tcp_connection_maps_transport_errors(monkeypatch, error, status):
    row = NotificationIntegration(
        name="System", description="", outbound_url="https://api.test:8443",
    )
    async def open_connection(_host, _port):
        raise error

    monkeypatch.setattr(integrations.asyncio, "open_connection", open_connection)
    with pytest.raises(HTTPException) as failure:
        await integrations.check_tcp_connection(row)
    assert failure.value.status_code == status
    assert "8443" in failure.value.detail

    row.outbound_url = None
    with pytest.raises(HTTPException) as missing:
        await integrations.check_tcp_connection(row)
    assert missing.value.status_code == 409


async def test_check_tcp_connection_closes_the_writer(monkeypatch):
    closed = []

    class Writer:
        def close(self):
            closed.append(True)

        async def wait_closed(self):
            closed.append("waited")

    async def open_connection(host, port):
        assert (host, port) == ("api.test", 80)
        return object(), Writer()

    monkeypatch.setattr(integrations.asyncio, "open_connection", open_connection)
    row = NotificationIntegration(name="System", description="", outbound_url="http://api.test")
    assert await integrations.check_tcp_connection(row) == 80
    assert closed == [True, "waited"]


def _http_row(**overrides) -> NotificationIntegration:
    values = {
        "name": "System", "description": "", "outbound_url": "https://api.test/private",
        "outbound_auth_type": "bearer", "outbound_token": "secret",
    }
    values.update(overrides)
    return NotificationIntegration(**values)


async def test_check_external_http_requires_a_url_and_credentials():
    with pytest.raises(HTTPException) as missing:
        await integrations.check_external_http(_http_row(outbound_url=None))
    assert missing.value.status_code == 409

    unavailable = await integrations.check_external_http(_http_row(outbound_token=None))
    assert unavailable["stage"] == "credentials"
    assert unavailable["status"] == "unavailable"


async def test_check_external_http_maps_transport_errors(monkeypatch):
    row = _http_row()
    client = SimpleNamespace(head=lambda *_a, **_k: object())
    monkeypatch.setattr(integrations.http_clients, "get_client", lambda **_kw: client)

    async def timeout(*_args, **_kwargs):
        raise httpx.TimeoutException("slow")

    monkeypatch.setattr(integrations, "observe_http", timeout)
    assert (await integrations.check_external_http(row))["stage"] == "transport"

    def connect(*_args, **_kwargs):
        error = httpx.ConnectError("tls")
        error.__cause__ = ssl.SSLError("certificate")
        raise error

    monkeypatch.setattr(integrations, "observe_http", connect)
    assert (await integrations.check_external_http(row))["stage"] == "tls"

    def refused(*_args, **_kwargs):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(integrations, "observe_http", refused)
    assert (await integrations.check_external_http(row))["stage"] == "connect"

    def broken(*_args, **_kwargs):
        raise httpx.ReadError("broken")

    monkeypatch.setattr(integrations, "observe_http", broken)
    assert (await integrations.check_external_http(row))["stage"] == "transport"


@pytest.mark.parametrize(
    ("code", "status"),
    [(204, "ok"), (401, "unavailable"), (405, "degraded"), (500, "degraded")],
)
async def test_check_external_http_reports_status_classes(monkeypatch, code, status):
    row = _http_row()
    monkeypatch.setattr(
        integrations.http_clients, "get_client",
        lambda **_kw: SimpleNamespace(head=lambda *_a, **_k: object()),
    )

    async def respond(*_args, **_kwargs):
        return httpx.Response(code)

    monkeypatch.setattr(integrations, "observe_http", respond)
    result = await integrations.check_external_http(row)
    assert result["stage"] == "http" and result["status"] == status
    assert result["http_status"] == code

    plain = _http_row(outbound_url="http://api.test/private")
    result = await integrations.check_external_http(plain)
    assert result["tls"] == "HTTP, без TLS"
