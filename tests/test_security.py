"""Security defaults: secure TLS, admin throttling, read-only tokens and secret storage."""
import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy import Column, Integer, MetaData, Table, create_engine, select

from gateway import main, security
from gateway.backend import secrets as secret_store
from gateway.backend.config import Settings
from gateway.backend.secrets import EncryptedText


@pytest.fixture(autouse=True)
def reset_login_limiter():
    main._LOGIN_FAILURES.clear()
    yield
    main._LOGIN_FAILURES.clear()


def test_tls_verification_is_enabled_by_default(monkeypatch):
    monkeypatch.delenv("GATEWAY_BOTX_VERIFY_TLS", raising=False)
    monkeypatch.delenv("GATEWAY_EXTERNAL_VERIFY_TLS", raising=False)
    settings = Settings(_env_file=None)
    assert settings.botx_verify_tls is True
    assert settings.external_verify_tls is True
    assert settings.skip_external_tls_verification is False


def test_botx_and_external_tls_switches_are_independent():
    botx_off = Settings(_env_file=None, botx_verify_tls=False)
    assert botx_off.skip_external_tls_verification is False
    external_off = Settings(_env_file=None, external_verify_tls=False)
    assert external_off.botx_verify_tls is True
    assert external_off.skip_external_tls_verification is True


def test_readonly_token_must_differ_from_admin_token():
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            admin_token="admin-secret",
            admin_readonly_token="admin-secret",
        )


def test_secret_encryption_roundtrip_and_legacy_fallback(monkeypatch):
    monkeypatch.setattr(
        secret_store.settings,
        "secret_encryption_key",
        Fernet.generate_key().decode("ascii"),
    )

    encrypted = secret_store.encrypt("plain-secret")

    assert encrypted is not None and encrypted.startswith("fernet:")
    assert secret_store.decrypt(encrypted) == "plain-secret"
    assert secret_store.encrypt(None) is None
    # Rows written before encryption was enabled stay readable and are re-encrypted on write.
    assert secret_store.decrypt("legacy-plaintext") == "legacy-plaintext"


def test_encrypted_text_column_hides_the_value_at_rest(monkeypatch):
    monkeypatch.setattr(
        secret_store.settings,
        "secret_encryption_key",
        Fernet.generate_key().decode("ascii"),
    )
    metadata = MetaData()
    credentials = Table(
        "credentials",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("value", EncryptedText),
    )
    engine = create_engine("sqlite://")
    try:
        metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(credentials.insert().values(id=1, value="s3cret"))

        with engine.connect() as connection:
            at_rest = connection.exec_driver_sql("SELECT value FROM credentials").scalar()
            assert at_rest is not None and at_rest.startswith("fernet:")
            assert connection.execute(select(credentials.c.value)).scalar() == "s3cret"
    finally:
        engine.dispose()


async def test_admin_login_is_throttled(monkeypatch):
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(main.settings, "admin_login_max_attempts", 3)
    monkeypatch.setattr(main.settings, "admin_login_lock_seconds", 60)
    transport = httpx.ASGITransport(app=main.app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(3):
            response = await client.post("/api/v1/admin/login", json={"token": "wrong"})
            assert response.status_code == 401

        blocked = await client.post("/api/v1/admin/login", json={"token": "wrong"})
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) > 0

        # A correct password must not bypass an active lockout.
        still_blocked = await client.post(
            "/api/v1/admin/login", json={"token": "admin-secret"}
        )
        assert still_blocked.status_code == 429


async def test_login_throttle_ignores_spoofed_proxy_header_by_default(monkeypatch):
    """Without GATEWAY_ADMIN_TRUST_PROXY_HEADERS a forged X-Real-IP must not
    change the throttling key (otherwise the lockout is trivially bypassed)."""
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(main.settings, "admin_login_max_attempts", 2)
    monkeypatch.setattr(main.settings, "admin_login_lock_seconds", 60)
    monkeypatch.setattr(main.settings, "admin_trust_proxy_headers", False)
    transport = httpx.ASGITransport(app=main.app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(2):
            response = await client.post(
                "/api/v1/admin/login",
                headers={"X-Real-IP": "203.0.113.99"},
                json={"token": "wrong"},
            )
            assert response.status_code == 401
        blocked = await client.post(
            "/api/v1/admin/login",
            headers={"X-Real-IP": "203.0.113.99"},
            json={"token": "wrong"},
        )
        assert blocked.status_code == 429


async def test_login_throttle_uses_proxy_header_when_enabled(monkeypatch):
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(main.settings, "admin_login_max_attempts", 2)
    monkeypatch.setattr(main.settings, "admin_login_lock_seconds", 60)
    monkeypatch.setattr(main.settings, "admin_trust_proxy_headers", True)
    transport = httpx.ASGITransport(app=main.app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(2):
            response = await client.post(
                "/api/v1/admin/login",
                headers={"X-Real-IP": "203.0.113.99"},
                json={"token": "wrong"},
            )
            assert response.status_code == 401
        blocked = await client.post(
            "/api/v1/admin/login",
            headers={"X-Real-IP": "203.0.113.99"},
            json={"token": "wrong"},
        )
        assert blocked.status_code == 429


async def test_readonly_admin_token_requires_enabled_admin(monkeypatch):
    monkeypatch.setattr(main.settings, "admin_token", "")
    monkeypatch.setattr(main.settings, "admin_readonly_token", "read-only-secret")
    transport = httpx.ASGITransport(app=main.app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/api/v1/admin/bot-templates",
            headers={"X-Admin-Token": "read-only-secret"},
        )
        assert response.status_code == 401


async def test_readonly_admin_token_only_reads(monkeypatch):
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(main.settings, "admin_readonly_token", "read-only-secret")
    transport = httpx.ASGITransport(app=main.app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        read = await client.get(
            "/api/v1/admin/bot-templates",
            headers={"X-Admin-Token": "read-only-secret"},
        )
        assert read.status_code == 200

        write = await client.post(
            "/api/v1/admin/bots",
            headers={"X-Admin-Token": "read-only-secret"},
            json={"name": "blocked"},
        )
        assert write.status_code == 401

        full = await client.get(
            "/api/v1/admin/bot-templates",
            headers={"X-Admin-Token": "admin-secret"},
        )
        assert full.status_code == 200


async def test_admin_session_cookie_roundtrip_and_logout(monkeypatch):
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    transport = httpx.ASGITransport(app=main.app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/admin/session")).status_code == 401

        login = await client.post("/api/v1/admin/login", json={"token": "admin-secret"})
        assert login.status_code == 200
        assert login.json() == {"authenticated": True}
        assert login.headers["cache-control"] == "no-store"
        cookie = login.cookies[main.ADMIN_SESSION_COOKIE]
        assert cookie

        session = await client.get("/api/v1/admin/session")
        assert session.status_code == 200 and session.json() == {"authenticated": True}

        logout = await client.post("/api/v1/admin/logout")
        assert logout.status_code == 204
        assert (await client.get("/api/v1/admin/session")).status_code == 401


def test_admin_session_signature_is_time_bounded(monkeypatch):
    monkeypatch.setattr(security.settings, "admin_token", "admin-secret")
    now = 1_800_000_000
    monkeypatch.setattr(security.time, "time", lambda: now)

    def cookie(timestamp: int) -> str:
        value = str(timestamp)
        return f"{value}.{security._session_signature(value)}"

    assert security._valid_admin_session(None) is False
    assert security._valid_admin_session("garbage") is False
    assert security._valid_admin_session(cookie(now)) is True
    assert security._valid_admin_session(cookie(now + 120)) is False
    assert security._valid_admin_session(cookie(now - security.ADMIN_SESSION_TTL - 1)) is False
    assert security._valid_admin_session(f"{now}.deadbeef") is False

    monkeypatch.setattr(security.settings, "admin_token", "")
    assert security._valid_admin_session(cookie(now)) is False


def test_login_retry_after_forgets_stale_windows(monkeypatch):
    monkeypatch.setattr(security.settings, "admin_login_lock_seconds", 60)
    now = 1_000.0
    monkeypatch.setattr(security.time, "monotonic", lambda: now)

    security._LOGIN_FAILURES["locked"] = (3, now - 100, now + 30)
    assert security._login_retry_after("locked") == 30

    security._LOGIN_FAILURES["expired"] = (3, now - 100, now - 1)
    assert security._login_retry_after("expired") == 0
    assert "expired" not in security._LOGIN_FAILURES

    security._LOGIN_FAILURES["stale"] = (1, now - 120, 0.0)
    assert security._login_retry_after("stale") == 0
    assert "stale" not in security._LOGIN_FAILURES


def test_record_login_failure_restarts_a_stale_window(monkeypatch):
    monkeypatch.setattr(security.settings, "admin_login_max_attempts", 3)
    monkeypatch.setattr(security.settings, "admin_login_lock_seconds", 60)
    now = 1_000.0
    monkeypatch.setattr(security.time, "monotonic", lambda: now)

    security._LOGIN_FAILURES["key"] = (2, now - 120, now - 1)
    security._record_login_failure("key")
    count, started, locked_until = security._LOGIN_FAILURES["key"]
    assert count == 1 and started == now and locked_until == 0.0


async def test_metrics_and_notification_tokens_are_checked(monkeypatch):
    from fastapi import HTTPException
    from starlette.requests import Request

    monkeypatch.setattr(security.settings, "metrics_token", "metrics-secret")
    monkeypatch.setattr(security.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(security.settings, "notification_token", "env-secret")
    request = Request({"type": "http", "method": "GET", "headers": []})

    assert await security.authorized_metrics(
        request, x_admin_token=None, x_metrics_token="metrics-secret",
    ) is None
    with pytest.raises(HTTPException):
        await security.authorized_metrics(request, x_admin_token=None, x_metrics_token="wrong")
    assert await security.authorized_metrics(
        request, x_admin_token="admin-secret", x_metrics_token=None,
    ) is None

    assert await security.authorized_notification(
        request, x_api_key="env-secret", x_notification_token=None, x_admin_token=None,
    ) is None
    with pytest.raises(HTTPException):
        await security.authorized_notification(
            request, x_api_key="bad-key", x_notification_token=None, x_admin_token=None,
        )
    # The hidden X-Notification-Token header is used when X-API-Key is absent.
    assert await security.authorized_notification(
        request, x_api_key=None, x_notification_token="env-secret",
        x_admin_token=None,
    ) is None


def test_secret_encryption_key_must_be_a_valid_fernet_key():
    with pytest.raises(ValidationError, match="ASCII"):
        Settings(_env_file=None, secret_encryption_key="ключ")
    with pytest.raises(ValidationError, match="Fernet key"):
        Settings(_env_file=None, secret_encryption_key="not-a-key")
    assert Settings(_env_file=None, secret_encryption_key="").secret_encryption_key == ""
