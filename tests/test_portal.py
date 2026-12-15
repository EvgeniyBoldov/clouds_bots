"""ML Portal payload validation and the assignments REST client."""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from gateway.backend import portal
from gateway.backend.integrations import ExternalSystem


def system(**overrides) -> ExternalSystem:
    values = {
        "id": 1,
        "name": "Portal",
        "url": "https://portal.test/api/v1/integrations/assignments",
        "auth_type": "bearer",
        "_token": "secret",
        "slug": "portal",
        "protocol": "rest",
        "source": "clouds:express",
    }
    values.update(overrides)
    return ExternalSystem(**values)


def event(**overrides) -> dict:
    values = {
        "run_id": uuid.uuid4(),
        "event_id": uuid.uuid4(),
        "sequence": 1,
        "kind": "progress",
        "status": "running",
        "result": {"text": "Working"},
    }
    values.update(overrides)
    return values


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"kind": "unknown", "status": "running"}, "Invalid assignment event"),
        ({"kind": "progress", "status": "completed"}, "Invalid assignment event"),
        ({"kind": "final", "status": "failed", "result": {}}, None),
        ({"kind": "final", "status": "cancelled", "result": {}}, None),
        ({"kind": "final", "status": "completed", "result": {}}, "requires text"),
        ({"kind": "final", "status": "completed", "result": {"text": "  "}}, "non-blank"),
        ({"kind": "final", "status": "completed", "result": {"text": "a\x00b"}}, "non-blank"),
        ({"kind": "final", "status": "completed", "result": {"text": 42}}, "non-blank"),
    ],
)
def test_assignment_callback_validates_kind_status_and_text(overrides, message):
    if message is None:
        assert portal.AssignmentCallback.model_validate(event(**overrides))
    else:
        with pytest.raises(ValueError, match=message):
            portal.AssignmentCallback.model_validate(event(**overrides))


@pytest.mark.parametrize(
    "result",
    [
        {"text": "Question?"},
        {"text": "Question?", "pause_id": "not-a-uuid", "response_schema": {"type": "string"}},
        {"text": "Question?", "pause_id": str(uuid.uuid4()), "response_schema": {"type": "integer"}},
        {"text": "Question?", "pause_id": str(uuid.uuid4())},
    ],
)
def test_question_events_require_a_pause_and_response_schema(result):
    with pytest.raises(ValueError, match="Question requires"):
        portal.AssignmentCallback.model_validate(event(
            kind="question", status="waiting_input", result=result,
        ))

    pause_id = str(uuid.uuid4())
    for schema_type in ("string", "boolean"):
        assert portal.AssignmentCallback.model_validate(event(
            kind="question", status="waiting_input",
            result={"text": "Question?", "pause_id": pause_id, "response_schema": {"type": schema_type}},
        ))


def test_portal_client_normalises_assignments_urls():
    client = portal.PortalClient(system(url="https://portal.test"))
    assert str(client.base_url) == f"https://portal.test{portal.PORTAL_PATH}"

    client = portal.PortalClient(system(url=(
        f"https://portal.test{portal.LEGACY_PATH}"
    )))
    assert str(client.base_url) == f"https://portal.test{portal.PORTAL_PATH}"

    for bad in (
        "https://portal.test/api/v1/other",
        "https://portal.test/api/v1/integrations/assignments?tenant=1",
        "https://portal.test/api/v1/integrations/assignments#fragment",
        "https://user:pass@portal.test/api/v1/integrations/assignments",
    ):
        with pytest.raises(ValueError, match="assignments collection URL"):
            portal.PortalClient(system(url=bad))


def test_portal_client_requires_a_source_unless_legacy():
    with pytest.raises(ValueError, match="идентификатор источника"):
        portal.PortalClient(system(source=None))

    legacy = portal.PortalClient(system(
        url=f"https://portal.test{portal.LEGACY_PATH}", source=None,
    ), legacy=True)
    assert legacy.legacy is True


async def test_portal_requests_carry_headers_and_user_context(monkeypatch):
    calls = []

    async def request(_self, method, route="", *, params=None, json=None, extra_headers=None):
        calls.append((method, route, params, json))
        return httpx.Response(200, json={})

    monkeypatch.setattr(portal.RestConnector, "request", request)
    client = portal.PortalClient(system(url="https://portal.test"))
    run_id, pause_id = uuid.uuid4(), uuid.uuid4()
    await client.reply(run_id, pause_id, "event-1", True, "user-1")
    await client.cancel(run_id, "event-2", "user-1")
    await client.ack(run_id, uuid.uuid4(), uuid.uuid4())
    assert calls[0][3] == {
        "event_id": "event-1", "pause_id": str(pause_id), "value": True,
        "user": {"clouds": "user-1"},
    }
    assert calls[1][3]["user"] == {"clouds": "user-1"}
    assert calls[2][1].endswith("/ack")

    # The legacy transport omits the new user envelope.
    legacy_calls = []
    legacy = portal.PortalClient(system(
        url=f"https://portal.test{portal.LEGACY_PATH}",
    ), legacy=True)

    async def legacy_request(_self, method, route="", *, params=None, json=None, extra_headers=None):
        legacy_calls.append(json)
        return httpx.Response(200, json={})

    monkeypatch.setattr(portal.RestConnector, "request", legacy_request)
    await legacy.reply(run_id, pause_id, "event-1", "answer", "user-1")
    await legacy.cancel(run_id, "event-2", "user-1")
    assert "user" not in legacy_calls[0] and "user" not in legacy_calls[1]

    headers = []
    original = portal.RestConnector.request

    async def capture(_self, method, route="", *, params=None, json=None, extra_headers=None):
        headers.append(extra_headers)
        return httpx.Response(200, json={"run_id": str(uuid.uuid4())})

    monkeypatch.setattr(portal.RestConnector, "request", capture)
    await portal.PortalClient(system(url="https://portal.test")).admit({})
    assert headers[-1] == {"X-Assignment-Connector": "clouds:express"}
    assert original is not None


def test_portal_admit_parses_the_run():
    client = portal.PortalClient(system(url="https://portal.test"))
    run_id = uuid.uuid4()
    client.request = AsyncMock(return_value=httpx.Response(200, json={"run_id": str(run_id)}))
    import asyncio

    admitted = asyncio.run(client.admit({"task": "x"}))
    assert admitted.run_id == run_id and admitted.status == "queued"


def make_run(**overrides):
    values = {
        "run_id": uuid.uuid4(),
        "cursor": 3,
        "sender_id": "user-1",
        "transport_bot_id": uuid.uuid4(),
        "chat_id": uuid.uuid4(),
        "source_message_id": uuid.uuid4(),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_portal_events_validates_the_stored_binding(monkeypatch):
    run = make_run()
    client = portal.PortalClient(system(url="https://portal.test"))
    destination = portal._destination(
        client.system.assignment_source(), run.transport_bot_id, run.chat_id, run.source_message_id,
    )
    payload = {
        "run_id": str(run.run_id),
        "user": {"clouds": run.sender_id},
        "reply_to": destination,
        "items": [{
            "event_id": str(uuid.uuid4()), "sequence": 1, "kind": "progress",
            "payload": {"text": "Working"},
        }],
    }
    client.request = AsyncMock(return_value=httpx.Response(200, json=payload))
    import asyncio

    [item] = asyncio.run(client.events(run))
    assert item.kind == "progress"
    assert client.request.await_args.kwargs["params"] == {"after_sequence": 3, "limit": 10}

    for field, value in (
        ("run_id", str(uuid.uuid4())),
        ("user", {"clouds": "someone-else"}),
        ("reply_to", {}),
    ):
        client.request = AsyncMock(return_value=httpx.Response(200, json={**payload, field: value}))
        with pytest.raises(ValueError, match="does not match"):
            asyncio.run(client.events(run))


def test_portal_selection_covers_auth_protocol_and_stored_urls():
    assert portal._portal(system(protocol="a2a")) is None
    assert portal._portal(system(auth_type="api_key")) is None
    assert portal._portal(system(_token=None)) is None
    assert portal._portal(system(source=None)) is None

    assert portal._portal(system(url="https://portal.test")) is not None
    assert portal._portal(
        system(url="https://portal.test"), stored_url="https://portal.test/api/v1/integrations/assignments",
    ) is not None
    assert portal._portal(
        system(url="https://other.test"), stored_url="https://portal.test/api/v1/integrations/assignments",
    ) is None


def test_portal_selection_supports_stored_legacy_urls():
    stored = f"https://portal.test{portal.LEGACY_PATH}"
    current = portal._portal(system(url=stored), stored_url=stored)
    assert current is not None and current.legacy is True
    assert portal._portal(system(url="https://other.test"), stored_url=stored) is None
    # A different URL for an A2A-style system is still rejected.
    assert portal._portal(system(url="https://portal.test", protocol="a2a"), stored_url=stored) is None
