import pytest

from gateway.backend.integrations import EchoHandler, HandlerRequest


@pytest.mark.asyncio
async def test_echo_handler_returns_input():
    request = HandlerRequest("b", "c", "personal", "u", "m", "hello")
    result = await EchoHandler().handle(request)
    assert result.status == "completed"
    assert result.text == "hello"


async def test_external_system_transport_inherits_tls_verification(monkeypatch):
    """REST-коннекторы внешних систем наследуют GATEWAY_BOTX_VERIFY_TLS."""
    import httpx

    from gateway.backend import integrations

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
    system = integrations.ExternalSystem(1, "Test", "https://internal.test/api", "none", None)
    for verify in (False, True):
        monkeypatch.setattr(integrations.settings, "botx_verify_tls", verify)
        await system.request("GET")
        assert seen["verify"] is verify
