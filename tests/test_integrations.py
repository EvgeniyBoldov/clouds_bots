import pytest

from gateway.backend.config import Settings
from gateway.backend.integrations import EchoHandler, HandlerRequest


@pytest.mark.asyncio
async def test_echo_handler_returns_input():
    request = HandlerRequest("b", "c", "personal", "u", "m", "hello")
    result = await EchoHandler().handle(request)
    assert result.status == "completed"
    assert result.text == "hello"


@pytest.mark.parametrize("skip", [False, True])
async def test_external_system_transport_uses_connection_tls_settings(monkeypatch, skip):
    import httpx

    from gateway.backend import integrations

    if skip:
        monkeypatch.setenv("GATEWAY_BOTX_VERIFY_TLS", "false")
    else:
        monkeypatch.delenv("GATEWAY_BOTX_VERIFY_TLS", raising=False)
    monkeypatch.setattr(integrations, "settings", Settings(_env_file=None))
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

    monkeypatch.setattr(httpx, "AsyncClient", CapturingClient)
    for verify in (False, True):
        system = integrations.ExternalSystem(1, "Test", "https://internal.test/api", "none", None, verify_tls=verify)
        await system.request("GET")
        assert seen["verify"] is (verify and not skip) and seen["trust_env"] is False
