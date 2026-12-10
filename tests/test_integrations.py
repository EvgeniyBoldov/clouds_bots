import pytest

from gateway.backend.config import Settings
from gateway.backend.integrations import EchoHandler, HandlerRequest


@pytest.mark.asyncio
async def test_echo_handler_returns_input():
    request = HandlerRequest("b", "c", "personal", "u", "m", "hello")
    result = await EchoHandler().handle(request)
    assert result.status == "completed"
    assert result.text == "hello"


def test_external_system_from_record_maps_every_connection_field():
    from types import SimpleNamespace

    from gateway.backend.integrations import ExternalSystem

    record = SimpleNamespace(
        id=7, name="Portal", outbound_url="https://portal.test/api", outbound_auth_type="bearer",
        outbound_token="secret", slug="portal", protocol="a2a", verify_tls=False,
        a2a_source="ml:portal", a2a_confirmation_enabled=True, a2a_input_enabled=True,
    )
    system = ExternalSystem.from_record(record)
    assert (
        system.id, system.name, system.url, system.auth_type, system.token, system.slug,
        system.protocol, system.verify_tls, system.source,
    ) == (7, "Portal", "https://portal.test/api", "bearer", "secret", "portal", "a2a", False, "ml:portal")
    assert system.a2a_confirmation_enabled is True
    assert system.a2a_input_enabled is True
    assert ExternalSystem.from_record(SimpleNamespace(outbound_url=None)) is None
    override = ExternalSystem.from_record(record, url="https://other.test/tasks", source="other")
    assert override.url == "https://other.test/tasks" and override.source == "other"


@pytest.mark.parametrize("skip", [False, True])
async def test_external_system_transport_uses_connection_tls_settings(monkeypatch, skip):
    import httpx

    from gateway.backend import http_clients, integrations

    # BotX verification is unrelated: disabling it must not weaken REST/A2A.
    monkeypatch.setattr(integrations, "settings", Settings(
        _env_file=None, botx_verify_tls=False, external_verify_tls=not skip,
    ))
    seen = {}

    class CapturingClient:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def request(self, *_args, **_kwargs):
            return httpx.Response(200, request=httpx.Request("GET", "https://internal.test/api"))

    monkeypatch.setattr(http_clients, "get_client", lambda **kwargs: CapturingClient(**kwargs))
    for verify in (False, True):
        system = integrations.ExternalSystem(1, "Test", "https://internal.test/api", "none", None, verify_tls=verify)
        await system.request("GET")
        assert seen["verify"] is (verify and not skip) and seen["trust_env"] is False
