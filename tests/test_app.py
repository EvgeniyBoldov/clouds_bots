"""Application composition: settings warnings, lifespan and admin request context."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx

from gateway import app as app_module
from gateway import main


async def test_startup_seeds_accounts_and_starts_workers(monkeypatch):
    calls = []

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    class FakeSessions:
        def begin(self):
            return FakeSession()

        def __call__(self):
            return FakeSession()

    async def seed(session):
        calls.append(("seed", session))

    async def load(session):
        calls.append(("load", session))
        return [SimpleNamespace(account_key=None)]

    async def run(self):
        await asyncio.sleep(60)

    class FakeWorker:
        def __init__(self, *args):
            self.args = args

    FakeWorker.run = run

    async def stop(application):
        for task in application.state.workers:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(app_module.db, "Session", FakeSessions())
    monkeypatch.setattr(app_module, "seed_bot_accounts", seed)
    monkeypatch.setattr(app_module, "load_accounts", load)
    monkeypatch.setattr(app_module, "SingleInstanceJobWorker", FakeWorker)
    monkeypatch.setattr(app_module, "CredentialSyncWorker", FakeWorker)
    monkeypatch.setattr(app_module, "_warn_insecure_settings", lambda: calls.append(("warn",)))

    application = SimpleNamespace(state=SimpleNamespace())
    await app_module.startup(application)
    try:
        assert len(application.state.workers) == 2
        assert all(not worker.done() for worker in application.state.workers)
        assert [name for name, *_ in calls] == ["warn", "seed", "load"]
    finally:
        await stop(application)


async def test_shutdown_cancels_workers_and_logs_failures(caplog):
    async def healthy():
        await asyncio.sleep(60)

    async def crashed():
        raise RuntimeError("worker exploded")

    healthy_task = asyncio.create_task(healthy())
    crashed_task = asyncio.create_task(crashed())
    await asyncio.sleep(0)

    async def fake_stop_all():
        pass

    from gateway import app as module

    original_http = module.http_clients.aclose_all
    original_db = module.db.dispose_engine
    module.http_clients.aclose_all = fake_stop_all
    module.db.dispose_engine = fake_stop_all
    try:
        application = SimpleNamespace(state=SimpleNamespace(workers=[healthy_task, crashed_task]))
        with caplog.at_level(logging.ERROR, logger="gateway"):
            await app_module.shutdown(application)
    finally:
        module.http_clients.aclose_all = original_http
        module.db.dispose_engine = original_db

    assert healthy_task.cancelled()
    assert crashed_task.done()
    assert "Background worker failed during shutdown" in caplog.text


async def test_shutdown_warns_and_cancels_again_for_pending_workers(monkeypatch):
    fake = SimpleNamespace(cancel=Mock(), cancelled=lambda: False, exception=lambda: None)
    warnings = []

    async def fake_wait(workers, timeout):
        assert timeout == app_module._SHUTDOWN_TIMEOUT_SECONDS
        return [], [fake]

    async def fake_gather(*args, **kwargs):
        return []

    monkeypatch.setattr(app_module.asyncio, "wait", fake_wait)
    monkeypatch.setattr(app_module.asyncio, "gather", fake_gather)
    monkeypatch.setattr(app_module.http_clients, "aclose_all", AsyncMock())
    monkeypatch.setattr(app_module.db, "dispose_engine", AsyncMock())
    monkeypatch.setattr(app_module.logger, "warning", lambda msg, *_args: warnings.append(msg))

    application = SimpleNamespace(state=SimpleNamespace(workers=[fake]))
    await app_module.shutdown(application)

    assert fake.cancel.call_count == 2
    assert any("did not stop" in message for message in warnings)


async def test_insecure_settings_are_logged(monkeypatch, caplog):
    monkeypatch.setattr(main.settings, "botx_verify_tls", False)
    monkeypatch.setattr(main.settings, "external_verify_tls", False)
    monkeypatch.setattr(main.settings, "agent_llm_verify_tls", False)
    monkeypatch.setattr(main.settings, "admin_token", "")
    monkeypatch.setattr(main.settings, "admin_cookie_secure", False)
    monkeypatch.setattr(main.settings, "secret_encryption_key", "")
    monkeypatch.setattr(main.settings, "docs_enabled", True)

    with caplog.at_level(logging.WARNING, logger="gateway"):
        app_module._warn_insecure_settings()

    assert "BotX TLS certificate verification is disabled" in caplog.text
    assert "TLS verification is disabled for REST and A2A" in caplog.text
    assert "TLS verification is disabled for LLM" in caplog.text
    assert "admin API is disabled" in caplog.text
    assert "GATEWAY_ADMIN_COOKIE_SECURE" not in caplog.text
    assert "credentials are stored unencrypted" in caplog.text
    assert "Interactive API docs are enabled" in caplog.text


async def test_secure_settings_do_not_log_warnings(monkeypatch, caplog):
    monkeypatch.setattr(main.settings, "botx_verify_tls", True)
    monkeypatch.setattr(main.settings, "external_verify_tls", True)
    monkeypatch.setattr(main.settings, "agent_llm_verify_tls", True)
    monkeypatch.setattr(main.settings, "admin_token", "secret")
    monkeypatch.setattr(main.settings, "admin_cookie_secure", True)
    monkeypatch.setattr(main.settings, "secret_encryption_key", "key")
    monkeypatch.setattr(main.settings, "docs_enabled", False)

    with caplog.at_level(logging.WARNING, logger="gateway"):
        app_module._warn_insecure_settings()

    assert caplog.records == []


async def test_insecure_cookie_flag_warns_only_when_admin_is_enabled(monkeypatch, caplog):
    monkeypatch.setattr(main.settings, "admin_token", "secret")
    monkeypatch.setattr(main.settings, "admin_cookie_secure", False)
    with caplog.at_level(logging.WARNING, logger="gateway"):
        app_module._warn_insecure_settings()
    assert "GATEWAY_ADMIN_COOKIE_SECURE is false" in caplog.text


def test_create_app_respects_the_docs_setting(monkeypatch):
    monkeypatch.setattr(main.settings, "docs_enabled", False)
    disabled = app_module.create_app()
    assert disabled.docs_url is None and disabled.openapi_url is None

    monkeypatch.setattr(main.settings, "docs_enabled", True)
    enabled = app_module.create_app()
    assert enabled.docs_url == "/docs" and enabled.openapi_url == "/openapi.json"


async def test_admin_requests_carry_a_request_id_header(monkeypatch):
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        admin_response = await client.get(
            "/api/v1/admin/bot-templates", headers={"X-Admin-Token": "admin-secret"},
        )
        assert admin_response.status_code == 200
        assert admin_response.headers["X-Request-ID"]

        public_response = await client.get("/health")
        assert public_response.status_code == 200
        assert "X-Request-ID" not in public_response.headers


async def test_health_ready_and_admin_bundle_routes(monkeypatch):
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import create_async_engine

    from gateway import db, routers

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(db, "engine", engine)
    # The SDK registers its own "/health/ready" before ours; exercise the route directly.
    application = FastAPI()
    application.include_router(routers.system.router)
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        ready = await client.get("/health/ready")
        assert ready.status_code == 200 and ready.json() == {"status": "ok"}

        for path, content_type in (
            ("/", "text/html"),
            ("/static/admin.css", "text/css"),
            ("/static/admin.js", "javascript"),
        ):
            response = await client.get(path)
            assert response.status_code == 200
            assert content_type in response.headers["content-type"]
            assert response.headers["cache-control"] == "no-store"
    await engine.dispose()
