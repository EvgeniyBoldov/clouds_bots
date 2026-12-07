"""The process-wide outbound transport pool."""
import httpx

from gateway.backend import http_clients


async def test_shared_client_reuses_one_pool_per_tls_and_proxy_mode(monkeypatch):
    created = []
    real_client = httpx.AsyncClient

    def respond(request):
        assert "cookie" not in request.headers
        return httpx.Response(200, headers={"Set-Cookie": "session=fixture; Path=/"})

    def capture(**kwargs):
        created.append(kwargs)
        return real_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", capture)
    http_clients._clients.clear()
    http_clients._loop = None

    verified = http_clients.get_client(verify=True)
    assert http_clients.get_client(verify=True) is verified
    unverified = http_clients.get_client(verify=False)
    assert unverified is not verified

    assert len(created) == 2
    assert created[0]["follow_redirects"] is False
    assert created[0]["trust_env"] is False
    assert created[1]["verify"] is False

    await verified.get("https://service.test", headers={"Authorization": "Bearer first"})
    await verified.get("https://service.test", headers={"Authorization": "Bearer second"})

    await http_clients.aclose_all()
    assert unverified.is_closed
    replacement = http_clients.get_client(verify=False)
    assert replacement is not unverified
    await http_clients.aclose_all()
