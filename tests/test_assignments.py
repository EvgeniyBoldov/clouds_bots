"""Assignment admission, user replies and portal polling edge cases."""
import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main
from gateway.backend import assignment_admission, assignment_polling, assignments
from gateway.backend.integrations import ExternalSystem, HandlerRequest
from gateway.backend.models import (
    AssignmentEvent,
    Base,
    Bot,
    InternalBot,
    Job,
    KopatychRun,
    NotificationIntegration,
)
from gateway.backend.portal import PortalEvent, PortalRun


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


@pytest.fixture
async def portal_world(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'assignments.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "kopatych_delivery_mode", "poll")
    monkeypatch.setattr(main.settings, "worker_poll_seconds", 0.01)
    bot_id, chat_id, sender = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions.begin() as session:
        system = NotificationIntegration(
            name="Portal", description="", slug="portal",
            outbound_url="https://portal.test/api/v1/integrations/assignments",
            outbound_auth_type="bearer", outbound_token="portal-token",
            a2a_source="clouds:express",
        )
        session.add_all([
            system,
            Bot(id=bot_id, name="Копатыч", cts_url="https://cts.test", secret_key="bot-secret"),
        ])
        await session.flush()
        internal = InternalBot(
            name="Копатыч", template_id="kopatych", botx_id=bot_id,
            external_system_id=system.id,
        )
        session.add(internal)
    system_id, internal_id = system.id, internal.id
    async with sessions() as session:
        system = await session.get(NotificationIntegration, system_id)
        internal = await session.get(InternalBot, internal_id)
    yield SimpleNamespace(
        engine=engine, sessions=sessions, bot_id=bot_id, chat_id=chat_id,
        sender=sender, system=system, internal=internal,
        connection=ExternalSystem.from_record(system),
    )
    await engine.dispose()


def make_request(world, payload: dict, **overrides) -> HandlerRequest:
    values = {
        "bot_id": str(world.bot_id), "chat_id": str(world.chat_id),
        "chat_type": "group" if payload.get("is_group") else "personal",
        "user_id": str(world.sender), "message_id": str(uuid.uuid4()),
        "text": payload.get("text", "поручение"),
        "metadata": {
            "is_mentioned": payload.get("is_mentioned", False),
            "is_reply_to_bot": payload.get("is_reply_to_bot", False),
            "reply": payload.get("reply"),
            "test_chat": payload.get("test_chat", False),
        },
        "internal_bot_id": str(world.internal.id),
        "external_system": world.connection,
    }
    values.update(overrides)
    return HandlerRequest(**values)


async def test_admission_ignores_unmentioned_group_messages_and_empty_text(portal_world):
    assert await assignment_admission.admit_assignment(
        make_request(portal_world, {"is_group": True, "is_mentioned": False})
    ) is None
    assert await assignment_admission.admit_assignment(
        make_request(portal_world, {"is_group": True, "is_mentioned": True, "text": "   "})
    ) is None


async def test_admission_reports_a_missing_portal_binding(portal_world):
    without_system = make_request(portal_world, {"is_group": False}, external_system=None)
    assert "не настроено" in await assignment_admission.admit_assignment(without_system)
    without_internal = make_request(portal_world, {"is_group": False}, internal_bot_id=None)
    assert "не настроено" in await assignment_admission.admit_assignment(without_internal)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("tenant_required", "активный тенант"),
        ("identity_not_linked", "Войдите в Почему"),
    ],
)
async def test_admission_surfaces_an_existing_local_run_state(portal_world, status, expected):
    source_id = uuid.uuid4()
    async with portal_world.sessions.begin() as session:
        session.add(KopatychRun(
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=source_id, status=status,
        ))
    response = await assignment_admission.admit_assignment(
        make_request(portal_world, {"is_group": True, "is_mentioned": True},
                     message_id=str(source_id))
    )
    assert expected in response


async def test_admission_detects_a_changed_binding(portal_world):
    source_id = uuid.uuid4()
    async with portal_world.sessions.begin() as session:
        session.add(KopatychRun(
            internal_bot_id=uuid.uuid4(), bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=source_id, status="pending",
        ))
    response = await assignment_admission.admit_assignment(
        make_request(portal_world, {"is_group": True, "is_mentioned": True},
                     message_id=str(source_id))
    )
    assert "изменилось" in response


@pytest.mark.parametrize(
    ("status_code", "expected", "stored"),
    [
        (401, "отклонила авторизацию", "unauthorized"),
        (503, "не принимает поручения", "portal_unavailable"),
    ],
)
async def test_admission_maps_portal_rejections(portal_world, monkeypatch, status_code, expected, stored):
    response = httpx.Response(status_code, request=httpx.Request("POST", "https://portal.test"))
    monkeypatch.setattr(
        assignments.PortalClient, "admit",
        AsyncMock(side_effect=httpx.HTTPStatusError("rejected", request=response.request, response=response)),
    )
    result = await assignment_admission.admit_assignment(
        make_request(portal_world, {"is_group": True, "is_mentioned": True})
    )
    assert expected in result
    async with portal_world.sessions() as session:
        run = await session.scalar(select(KopatychRun))
    assert run.status == stored and run.run_id is None


async def test_admission_requires_a_tenant_and_rejects_unknown_identity(portal_world, monkeypatch):
    def rejection(code):
        response = httpx.Response(
            403, json={"detail": {"code": code}},
            request=httpx.Request("POST", "https://portal.test"),
        )
        return httpx.HTTPStatusError("forbidden", request=response.request, response=response)

    monkeypatch.setattr(assignments.PortalClient, "admit", AsyncMock(side_effect=rejection("tenant_required")))
    result = await assignment_admission.admit_assignment(
        make_request(portal_world, {"is_group": True, "is_mentioned": True})
    )
    assert "активный тенант" in result

    monkeypatch.setattr(assignments.PortalClient, "admit", AsyncMock(side_effect=rejection("identity_not_linked")))
    monkeypatch.setattr(assignment_admission, "_resolve_sender_mail", AsyncMock(return_value=None))
    result = await assignment_admission.admit_assignment(
        make_request(portal_world, {"is_group": True, "is_mentioned": True})
    )
    assert "через LDAP" in result

    monkeypatch.setattr(assignments.PortalClient, "admit", AsyncMock(side_effect=rejection("something_else")))
    with pytest.raises(httpx.HTTPStatusError):
        await assignment_admission.admit_assignment(
            make_request(portal_world, {"is_group": True, "is_mentioned": True})
        )


async def test_admission_retries_identity_with_the_resolved_mail(portal_world, monkeypatch):
    def rejection(code):
        response = httpx.Response(
            403, json={"detail": {"code": code}},
            request=httpx.Request("POST", "https://portal.test"),
        )
        return httpx.HTTPStatusError("forbidden", request=response.request, response=response)

    calls = {"n": 0}

    async def admit(_self, payload):
        calls["n"] += 1
        if calls["n"] == 1:
            assert payload["user"] == {"clouds": str(portal_world.sender)}
            raise rejection("identity_not_linked")
        assert payload["user"]["mail"] == "user@example.org"
        assert payload["data"]["referenced_context"]["text"] == "исходный вопрос"
        return PortalRun(run_id=uuid.uuid4())

    monkeypatch.setattr(assignments.PortalClient, "admit", admit)
    monkeypatch.setattr(
        assignment_admission, "_resolve_sender_mail", AsyncMock(return_value="user@example.org"),
    )
    result = await assignment_admission.admit_assignment(
        make_request(portal_world, {
            "is_group": True, "is_mentioned": True,
            "reply": {"body": "исходный вопрос", "message_id": "m-0"},
        })
    )
    assert result is None and calls["n"] == 2
    async with portal_world.sessions() as session:
        run = await session.scalar(select(KopatychRun))
    assert run.run_id is not None and run.identity_mail is None


async def test_admission_fails_when_the_identity_retry_is_rejected(portal_world, monkeypatch):
    def rejection(code):
        response = httpx.Response(
            403, json={"detail": {"code": code}},
            request=httpx.Request("POST", "https://portal.test"),
        )
        return httpx.HTTPStatusError("forbidden", request=response.request, response=response)

    monkeypatch.setattr(assignments.PortalClient, "admit", AsyncMock(side_effect=rejection("identity_not_linked")))
    monkeypatch.setattr(
        assignment_admission, "_resolve_sender_mail", AsyncMock(return_value="user@example.org"),
    )
    result = await assignment_admission.admit_assignment(
        make_request(portal_world, {"is_group": True, "is_mentioned": True})
    )
    assert "проверьте доступ к тенанту" in result


async def test_admission_detects_a_portal_run_id_swap(portal_world, monkeypatch):
    source_id = uuid.uuid4()
    new_run_id = uuid.uuid4()

    async def admit(_self, payload):
        request_id = uuid.UUID(payload["event_id"])
        async with portal_world.sessions.begin() as session:
            row = await session.get(KopatychRun, request_id, with_for_update=True)
            row.run_id = uuid.uuid4()
        return PortalRun(run_id=new_run_id)

    monkeypatch.setattr(assignments.PortalClient, "admit", admit)
    with pytest.raises(ValueError, match="changed the external run ID"):
        await assignment_admission.admit_assignment(
            make_request(portal_world, {"is_group": True, "is_mentioned": True},
                         message_id=str(source_id))
        )


async def test_admission_includes_a_stored_identity_mail(portal_world, monkeypatch):
    source_id = uuid.uuid4()
    async with portal_world.sessions.begin() as session:
        session.add(KopatychRun(
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=source_id, status="pending",
            identity_mail="stored@example.org",
        ))
    seen = {}

    async def admit(_self, payload):
        seen.update(payload["user"])
        return PortalRun(run_id=uuid.uuid4())

    monkeypatch.setattr(assignments.PortalClient, "admit", admit)
    assert await assignment_admission.admit_assignment(
        make_request(portal_world, {"is_group": True, "is_mentioned": True},
                     message_id=str(source_id))
    ) is None
    assert seen["mail"] == "stored@example.org"


async def test_resolve_sender_mail_requires_matching_ad_identity(portal_world, monkeypatch):
    request = make_request(portal_world, {}, metadata={
        "sender_ad_login": "login", "sender_ad_domain": "corp",
    })
    assert await assignment_admission._resolve_sender_mail(
        make_request(portal_world, {}, metadata={})
    ) is None

    class FakeClient:
        record = None

        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def find_user_by_ad(self, login, domain):
            assert (login, domain) == ("login", "corp")
            return FakeClient.record

    monkeypatch.setattr(assignment_admission, "BotXClient", FakeClient)
    FakeClient.record = {
        "user_huid": str(portal_world.sender), "email": "  user@example.org ",
    }
    assert await assignment_admission._resolve_sender_mail(request) == "user@example.org"

    FakeClient.record = {"user_huid": str(uuid.uuid4()), "email": "other@example.org"}
    assert await assignment_admission._resolve_sender_mail(request) is None

    FakeClient.record = {"user_huid": str(portal_world.sender), "email": "not-an-email"}
    assert await assignment_admission._resolve_sender_mail(request) is None

    async with portal_world.sessions.begin() as session:
        (await session.get(Bot, portal_world.bot_id)).secret_key = None
    assert await assignment_admission._resolve_sender_mail(request) is None


@pytest.mark.parametrize(
    ("text", "response_type", "expected"),
    [
        ("  да  ", "boolean", True),
        ("YES", "boolean", True),
        ("true", "boolean", True),
        ("нет", "boolean", False),
        ("no", "boolean", False),
        ("false", "boolean", False),
        ("maybe", "boolean", None),
        (" текст ", None, "текст"),
        ("   ", None, None),
    ],
)
def test_answer_formatting(text, response_type, expected):
    assert assignment_admission._answer(text, response_type) == expected


def test_identity_error_only_reads_machine_codes():
    def error(status, body):
        response = httpx.Response(
            status, json=body, request=httpx.Request("POST", "https://portal.test"),
        )
        return httpx.HTTPStatusError("x", request=response.request, response=response)

    assert assignment_admission._identity_error(error(500, {})) is None
    assert assignment_admission._identity_error(error(403, {"detail": {"code": "tenant_required"}})) == (
        "tenant_required"
    )
    assert assignment_admission._identity_error(error(403, {"detail": "plain"})) is None

    response = httpx.Response(403, content=b"not-json", request=httpx.Request("POST", "https://portal.test"))
    assert assignment_admission._identity_error(
        httpx.HTTPStatusError("x", request=response.request, response=response)
    ) is None


async def test_replies_require_a_quoted_question(portal_world):
    assert await assignment_admission.answer_assignment(
        make_request(portal_world, {"is_group": True})
    ) is None
    assert "Ответьте" in await assignment_admission.cancel_assignment(
        make_request(portal_world, {"is_group": True})
    )


async def test_reply_reports_a_missing_or_stale_assignment(portal_world, monkeypatch):
    reply_id = uuid.uuid4()
    response = await assignment_admission.answer_assignment(make_request(portal_world, {
        "is_group": True, "is_reply_to_bot": True, "reply": {"message_id": str(reply_id)},
    }))
    assert "не найдено" in response

    run_id = uuid.uuid4()
    async with portal_world.sessions.begin() as session:
        session.add(KopatychRun(
            request_id=uuid.uuid4(), run_id=run_id,
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="waiting_confirmation",
            question_message_id=reply_id, pause_id=None, response_type="boolean",
        ))
    response = await assignment_admission.answer_assignment(make_request(portal_world, {
        "is_group": True, "is_reply_to_bot": True, "reply": {"message_id": str(reply_id)},
    }))
    assert "уже закрыто" in response


async def test_reply_validates_the_answer_and_maps_portal_errors(portal_world, monkeypatch):
    reply_id = uuid.uuid4()
    pause_id = uuid.uuid4()
    async with portal_world.sessions.begin() as session:
        session.add(KopatychRun(
            request_id=uuid.uuid4(), run_id=uuid.uuid4(),
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="waiting_confirmation",
            question_message_id=reply_id, pause_id=pause_id, response_type="boolean",
        ))

    def request(text):
        return make_request(portal_world, {
            "is_group": True, "is_reply_to_bot": True, "text": text,
            "reply": {"message_id": str(reply_id)},
        })

    assert "«да» или «нет»" in await assignment_admission.answer_assignment(request("maybe"))

    async with portal_world.sessions.begin() as session:
        (await session.scalar(select(KopatychRun))).response_type = None
    assert "текст уточнения" in await assignment_admission.answer_assignment(request(""))

    async with portal_world.sessions.begin() as session:
        (await session.scalar(select(KopatychRun))).response_type = "text"

    for status_code, expected in ((409, "уже закрыто"), (422, "не принял ответ")):
        response = httpx.Response(status_code, request=httpx.Request("POST", "https://portal.test"))
        monkeypatch.setattr(
            assignments.PortalClient, "reply",
            AsyncMock(side_effect=httpx.HTTPStatusError(
                "x", request=response.request, response=response,
            )),
        )
        assert expected in await assignment_admission.answer_assignment(request("ответ"))

    monkeypatch.setattr(assignments.PortalClient, "reply", AsyncMock(return_value=None))
    assert await assignment_admission.answer_assignment(request("ответ")) is None

    response = httpx.Response(500, request=httpx.Request("POST", "https://portal.test"))
    monkeypatch.setattr(
        assignments.PortalClient, "reply",
        AsyncMock(side_effect=httpx.HTTPStatusError("x", request=response.request, response=response)),
    )
    with pytest.raises(httpx.HTTPStatusError):
        await assignment_admission.answer_assignment(request("ответ"))


async def test_cancel_assignment_checks_the_binding_and_calls_the_portal(portal_world, monkeypatch):
    message_id = uuid.uuid4()
    cancel = AsyncMock(return_value=None)
    monkeypatch.setattr(assignments.PortalClient, "cancel", cancel)

    assert "не найдено" in await assignment_admission.cancel_assignment(make_request(portal_world, {
        "is_group": True, "reply": {"message_id": str(message_id)},
    }))

    async with portal_world.sessions.begin() as session:
        session.add(KopatychRun(
            request_id=uuid.uuid4(), run_id=uuid.uuid4(),
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="waiting_confirmation",
            last_message_id=message_id, terminal=False,
        ))

    request = make_request(portal_world, {
        "is_group": True, "reply": {"message_id": str(message_id)},
    })
    assert await assignment_admission.cancel_assignment(request) is None
    cancel.assert_awaited_once()
    run_id = cancel.await_args.args[0]
    assert cancel.await_args.args[1] == request.message_id
    assert run_id


async def test_mark_admission_failed_only_touches_pending_runs(portal_world):
    source_id = uuid.uuid4()
    async with portal_world.sessions.begin() as session:
        session.add_all([
            KopatychRun(
                internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
                external_system_id=portal_world.system.id,
                portal_url=str(portal_world.connection.url),
                chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
                source_message_id=source_id, status="pending",
            ),
            KopatychRun(
                internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
                external_system_id=portal_world.system.id,
                portal_url=str(portal_world.connection.url),
                chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
                source_message_id=uuid.uuid4(), run_id=uuid.uuid4(), status="pending",
            ),
        ])
    async with portal_world.sessions.begin() as session:
        await assignment_admission.mark_admission_failed(session, portal_world.bot_id, str(source_id))
        await assignment_admission.mark_admission_failed(session, portal_world.bot_id, "not-a-uuid")
    async with portal_world.sessions() as session:
        rows = (await session.scalars(select(KopatychRun).order_by(KopatychRun.source_message_id))).all()
    statuses = {row.source_message_id: row.status for row in rows}
    assert statuses[source_id] == "admission_failed"
    assert sorted(statuses.values()) == ["admission_failed", "pending"]


async def test_poll_run_skips_runs_that_are_not_ready(portal_world, monkeypatch):
    portal_calls = []

    def portal(*_args, **_kwargs):
        portal_calls.append(True)

    monkeypatch.setattr(assignment_polling, "_portal", portal)
    assert await assignment_polling._poll_run(portal_world.sessions, object(), uuid.uuid4()) is None

    async with portal_world.sessions.begin() as session:
        push = KopatychRun(
            request_id=uuid.uuid4(), run_id=uuid.uuid4(),
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="queued", delivery_mode="push",
        )
        session.add(push)
    assert await assignment_polling._poll_run(portal_world.sessions, object(), push.request_id) is None
    assert not portal_calls


async def test_poll_run_acks_a_terminal_run_and_stops(portal_world, monkeypatch):
    acked = []

    class FakeClient:
        async def ack(self, run_id, event_id, message_id):
            acked.append((run_id, event_id, message_id))

        async def events(self, _run):
            raise AssertionError("terminal runs must not be polled")

    monkeypatch.setattr(assignment_polling, "_portal", lambda *_a, **_k: FakeClient())
    run_id, ack_id, message_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with portal_world.sessions.begin() as session:
        session.add(KopatychRun(
            request_id=uuid.uuid4(), run_id=run_id,
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="completed", terminal=True,
            pending_ack_id=ack_id, last_message_id=message_id,
        ))
    async with portal_world.sessions() as session:
        request_id = (await session.scalar(select(KopatychRun))).request_id
    await assignment_polling._poll_run(portal_world.sessions, object(), request_id)
    assert acked == [(run_id, ack_id, message_id)]
    async with portal_world.sessions() as session:
        assert (await session.get(KopatychRun, request_id)).pending_ack_id is None


async def test_poll_run_rejects_a_sequence_gap(portal_world, monkeypatch):
    class FakeClient:
        async def events(self, _run):
            return [PortalEvent(
                sequence=2, event_id=uuid.uuid4(), kind="accepted", payload={},
            )]

    monkeypatch.setattr(assignment_polling, "_portal", lambda *_a, **_k: FakeClient())
    async with portal_world.sessions.begin() as session:
        session.add(KopatychRun(
            request_id=uuid.uuid4(), run_id=uuid.uuid4(),
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="queued",
        ))
    async with portal_world.sessions() as session:
        request_id = (await session.scalar(select(KopatychRun))).request_id
    with pytest.raises(ValueError, match="not contiguous"):
        await assignment_polling._poll_run(portal_world.sessions, object(), request_id)


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_run"),
    [
        (httpx.ConnectError("down"), "failed", "queued"),
        (RuntimeError("boom"), "uncertain", "delivery_uncertain"),
    ],
)
async def test_poll_run_records_delivery_failures(
    portal_world, monkeypatch, error, expected_status, expected_run,
):
    event = PortalEvent(
        sequence=1, event_id=uuid.uuid4(), kind="accepted",
        payload={"content": "Привет", "pause_id": str(uuid.uuid4())},
    )

    class FakeClient:
        async def events(self, _run):
            return [event]

        async def ack(self, *_args):
            return None

    async def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(assignment_polling, "_portal", lambda *_a, **_k: FakeClient())
    monkeypatch.setattr(assignment_polling, "_reply_to_assignment", fail)
    async with portal_world.sessions.begin() as session:
        session.add(KopatychRun(
            request_id=uuid.uuid4(), run_id=uuid.uuid4(),
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="queued",
        ))
    async with portal_world.sessions() as session:
        request_id = (await session.scalar(select(KopatychRun))).request_id

    with pytest.raises(type(error)):
        await assignment_polling._poll_run(portal_world.sessions, object(), request_id)

    async with portal_world.sessions() as session:
        run = await session.get(KopatychRun, request_id)
        job = await session.scalar(select(Job))
    assert job.status == expected_status
    assert run.status == expected_run


async def test_start_poll_delivery_marks_an_inflight_run_uncertain(portal_world):
    from gateway.backend.assignment_delivery import _assignment_job_payload

    run_id = uuid.uuid4()
    async with portal_world.sessions.begin() as session:
        run = KopatychRun(
            request_id=uuid.uuid4(), run_id=run_id,
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="queued",
        )
        session.add(run)
        await session.flush()
        event_id = uuid.uuid4()
        session.add(AssignmentEvent(
            request_id=run.request_id, event_id=event_id, sequence=1,
            payload={"kind": "accepted", "content": "Привет"},
        ))
        session.add(Job(
            bot_id=run.transport_bot_id, chat_id=run.chat_id, status="polling",
            payload=_assignment_job_payload(run, event_id, "accepted", "Привет"),
        ))
    async with portal_world.sessions() as session:
        saved = await session.get(KopatychRun, run.request_id)

    event = PortalEvent(
        sequence=1, event_id=event_id, kind="accepted", payload={"content": "Привет"},
    )
    job_id = await assignment_polling._start_poll_delivery(
        portal_world.sessions, saved, event, "Привет",
    )
    assert job_id is None
    async with portal_world.sessions() as session:
        run = await session.get(KopatychRun, saved.request_id)
        job = await session.scalar(select(Job))
    assert run.status == "delivery_uncertain"
    assert job.status == "uncertain"
    assert job.payload["delivery_error"] == "delivery_unconfirmed"


async def test_start_poll_delivery_recreates_a_missing_job(portal_world):
    async with portal_world.sessions.begin() as session:
        run = KopatychRun(
            request_id=uuid.uuid4(), run_id=uuid.uuid4(),
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="queued",
        )
        session.add(run)
        event_id = uuid.uuid4()
        session.add(AssignmentEvent(
            request_id=run.request_id, event_id=event_id, sequence=1,
            payload={"kind": "accepted", "content": "Привет"},
        ))
    async with portal_world.sessions() as session:
        saved = await session.get(KopatychRun, run.request_id)

    event = PortalEvent(
        sequence=1, event_id=event_id, kind="accepted", payload={"content": "Привет"},
    )
    job_id = await assignment_polling._start_poll_delivery(
        portal_world.sessions, saved, event, "Привет",
    )
    assert job_id is not None
    async with portal_world.sessions() as session:
        job = await session.get(Job, job_id)
    assert job.status == "polling" and job.chat_id == portal_world.chat_id


async def test_start_poll_delivery_ignores_duplicate_and_uncertain_runs(portal_world):
    async with portal_world.sessions.begin() as session:
        run = KopatychRun(
            request_id=uuid.uuid4(), run_id=uuid.uuid4(),
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="delivery_uncertain", cursor=2,
        )
        session.add(run)
    async with portal_world.sessions() as session:
        saved = await session.get(KopatychRun, run.request_id)

    event = PortalEvent(
        sequence=1, event_id=uuid.uuid4(), kind="accepted", payload={"content": "Привет"},
    )
    assert await assignment_polling._start_poll_delivery(
        portal_world.sessions, saved, event, "Привет",
    ) is None
    assert await assignment_polling._start_poll_delivery(
        portal_world.sessions, saved, event.model_copy(update={"sequence": 3}), "Привет",
    ) is None


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: httpx.HTTPStatusError(
            "unauthorized",
            request=httpx.Request("GET", "https://portal.test"),
            response=httpx.Response(401, request=httpx.Request("GET", "https://portal.test")),
        ),
        lambda: httpx.HTTPStatusError(
            "server",
            request=httpx.Request("GET", "https://portal.test"),
            response=httpx.Response(500, request=httpx.Request("GET", "https://portal.test")),
        ),
        lambda: httpx.ConnectError("down"),
        lambda: RuntimeError("boom"),
    ],
)
async def test_poll_loop_reschedules_after_portal_errors(
    portal_world, monkeypatch, error_factory,
):
    start = datetime.now(UTC).replace(tzinfo=None)
    async with portal_world.sessions.begin() as session:
        session.add(KopatychRun(
            request_id=uuid.uuid4(), run_id=uuid.uuid4(),
            internal_bot_id=portal_world.internal.id, bot_id=portal_world.bot_id,
            external_system_id=portal_world.system.id,
            portal_url=str(portal_world.connection.url),
            chat_id=portal_world.chat_id, sender_id=str(portal_world.sender),
            source_message_id=uuid.uuid4(), status="queued",
            delivery_mode="poll", poll_after=start - timedelta(seconds=1),
        ))

    calls = {"n": 0}

    async def poll(*_args):
        calls["n"] += 1
        raise error_factory()

    monkeypatch.setattr(assignment_polling, "_poll_run", poll)
    task = asyncio.create_task(
        assignment_polling.poll_portal_runs(portal_world.sessions, object())
    )
    try:
        async with asyncio.timeout(5):
            while True:
                async with portal_world.sessions() as session:
                    row = await session.scalar(select(KopatychRun))
                    if row.poll_after > start + timedelta(seconds=10):
                        break
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert calls["n"] >= 1


async def make_delivery_run(portal_world, **overrides) -> KopatychRun:
    values = {
        "request_id": uuid.uuid4(), "run_id": uuid.uuid4(),
        "internal_bot_id": portal_world.internal.id, "bot_id": portal_world.bot_id,
        "external_system_id": portal_world.system.id,
        "portal_url": str(portal_world.connection.url),
        "chat_id": portal_world.chat_id, "sender_id": str(portal_world.sender),
        "source_message_id": uuid.uuid4(), "status": "queued",
        "delivery_mode": "push", "callback_sequence": 0,
    }
    values.update(overrides)
    async with portal_world.sessions.begin() as session:
        run = KopatychRun(**values)
        session.add(run)
        await session.flush()
        session.expunge(run)
    return run


def callback_payload(run, **overrides) -> dict:
    values = {
        "run_id": str(run.run_id), "event_id": str(uuid.uuid4()), "sequence": 1,
        "kind": "progress", "status": "running", "result": {"text": "Working"},
    }
    values.update(overrides)
    return values


def test_assignment_contents_cover_every_event_kind():
    from gateway.backend.assignment_delivery import _callback_text, _content
    from gateway.backend.portal import AssignmentCallback

    def event(kind, payload):
        return PortalEvent(sequence=1, event_id=uuid.uuid4(), kind=kind, payload=payload)

    assert _content(event("accepted", {})) == "Копатыч принял поручение."
    with pytest.raises(ValueError, match="no text"):
        _content(event("waiting_input", {}))
    assert "Ответьте «да» или «нет»" in _content(event(
        "waiting_confirmation", {"content": "Точно?", "interaction": {"response_schema": {"type": "boolean"}}},
    ))
    assert "Ответьте на это сообщение" in _content(event("waiting_input", {"content": "Вопрос?"}))
    assert _content(event("completed", {})) == "Поручение выполнено."
    assert _content(event("failed", {})) == "Не удалось выполнить поручение."
    assert _content(event("cancelled", {})) == "Поручение отменено."
    assert _content(event("progress", {"text": "Шаг"})) == "Шаг"
    assert _content(event("waiting_timer", {"content": "Пауза"})) == "Пауза"
    with pytest.raises(ValueError, match="Unsupported"):
        _content(event("unexpected", {}))

    def callback(**overrides):
        values = {
            "run_id": uuid.uuid4(), "event_id": uuid.uuid4(), "sequence": 1,
            "kind": "question", "status": "waiting_input",
            "result": {
                "text": "Вопрос?", "pause_id": str(uuid.uuid4()),
                "response_schema": {"type": "string"},
            },
        }
        values.update(overrides)
        return AssignmentCallback.model_validate(values)

    assert _callback_text(callback()) == "Вопрос?\nОтветьте на это сообщение."
    assert _callback_text(callback(kind="final", status="failed", result={})) == (
        "Не удалось выполнить поручение."
    )
    assert _callback_text(callback(kind="final", status="cancelled", result={})) == (
        "Поручение отменено."
    )
    assert _callback_text(callback(kind="final", status="completed", result={"text": "Готово"})) == "Готово"


async def test_enqueue_assignment_event_validates_bindings_and_sequences(portal_world):
    from fastapi import HTTPException

    from gateway.backend.assignment_delivery import enqueue_assignment_event
    from gateway.backend.portal import AssignmentCallback

    payload = {
        "run_id": str(uuid.uuid4()), "event_id": str(uuid.uuid4()), "sequence": 1,
        "kind": "progress", "status": "running", "result": {"text": "Working"},
    }
    event = AssignmentCallback.model_validate(payload)
    async with portal_world.sessions.begin() as session:
        with pytest.raises(HTTPException) as missing:
            await enqueue_assignment_event(session, portal_world.system.id, event)
    assert missing.value.detail == {"code": "binding_pending"}

    run = await make_delivery_run(portal_world, delivery_mode="poll")
    async with portal_world.sessions.begin() as session:
        event = AssignmentCallback.model_validate({**payload, "run_id": str(run.run_id)})
        with pytest.raises(HTTPException) as scoped:
            await enqueue_assignment_event(
                session, portal_world.system.id, event, bot_scope=uuid.uuid4(),
            )
        assert scoped.value.detail == {"code": "run_not_found"}
        with pytest.raises(HTTPException) as conflict:
            await enqueue_assignment_event(session, portal_world.system.id, event)
        assert conflict.value.detail == {"code": "delivery_mode_conflict"}

    run = await make_delivery_run(portal_world)
    first = AssignmentCallback.model_validate({
        **payload, "run_id": str(run.run_id),
    })
    async with portal_world.sessions.begin() as session:
        await enqueue_assignment_event(session, portal_world.system.id, first, bot_scope=run.bot_id)
        await enqueue_assignment_event(session, portal_world.system.id, first)  # idempotent
    async with portal_world.sessions() as session:
        run = await session.get(KopatychRun, run.request_id)
        events = (await session.scalars(select(AssignmentEvent))).all()
        job = await session.scalar(select(Job))
    assert run.callback_sequence == 1 and len(events) == 1
    assert job.payload["kind"] == "assignment_event"

    conflicting = AssignmentCallback.model_validate({
        **payload, "run_id": str(run.run_id), "result": {"text": "different"},
    })
    async with portal_world.sessions.begin() as session:
        with pytest.raises(HTTPException) as conflict:
            await enqueue_assignment_event(session, portal_world.system.id, conflicting)
    assert conflict.value.detail == {"code": "event_conflict"}

    gap = AssignmentCallback.model_validate({
        **payload, "event_id": str(uuid.uuid4()), "run_id": str(run.run_id), "sequence": 5,
    })
    async with portal_world.sessions.begin() as session:
        with pytest.raises(HTTPException) as gap_failure:
            await enqueue_assignment_event(session, portal_world.system.id, gap)
    assert gap_failure.value.detail == {"code": "sequence_gap", "expected_sequence": 2}

    async with portal_world.sessions.begin() as session:
        (await session.get(KopatychRun, run.request_id)).terminal = True
    final = AssignmentCallback.model_validate({
        **payload, "event_id": str(uuid.uuid4()), "run_id": str(run.run_id), "sequence": 2,
        "kind": "final", "status": "completed", "result": {"text": "Done"},
    })
    async with portal_world.sessions.begin() as session:
        with pytest.raises(HTTPException) as closed:
            await enqueue_assignment_event(session, portal_world.system.id, final)
    assert closed.value.detail == {"code": "assignment_closed"}


async def test_deliver_assignment_event_handles_missing_and_disabled_bindings(portal_world):
    from gateway.backend.assignment_delivery import deliver_assignment_event

    with pytest.raises(ValueError, match="lost its local request"):
        await deliver_assignment_event(portal_world.sessions, object(), {
            "request_id": str(uuid.uuid4()), "event_id": str(uuid.uuid4()),
        })

    run = await make_delivery_run(portal_world)
    async with portal_world.sessions.begin() as session:
        session.add(AssignmentEvent(
            request_id=run.request_id, event_id=uuid.uuid4(), sequence=1,
            payload=callback_payload(run, kind="progress", status="running"),
        ))
    async with portal_world.sessions() as session:
        event_id = (await session.scalar(select(AssignmentEvent))).event_id
    payload = {"request_id": str(run.request_id), "event_id": str(event_id)}

    async with portal_world.sessions.begin() as session:
        (await session.get(Bot, portal_world.bot_id)).enabled = False
    with pytest.raises(ValueError, match="disabled"):
        await deliver_assignment_event(portal_world.sessions, object(), payload)

    async with portal_world.sessions.begin() as session:
        (await session.get(Bot, portal_world.bot_id)).enabled = True
        event = await session.get(AssignmentEvent, (run.request_id, event_id))
        event.delivered_message_id = uuid.uuid4()
    delivered = await deliver_assignment_event(portal_world.sessions, object(), payload)
    assert delivered == event.delivered_message_id


async def test_deliver_assignment_event_sends_botx_and_rejects_empty_ids(portal_world):
    from gateway.backend.assignment_delivery import deliver_assignment_event

    run = await make_delivery_run(portal_world)
    async with portal_world.sessions.begin() as session:
        session.add(AssignmentEvent(
            request_id=run.request_id, event_id=uuid.uuid4(), sequence=1,
            payload=callback_payload(run, kind="final", status="completed", result={"text": "Готово"}),
        ))
    async with portal_world.sessions() as session:
        event_id = (await session.scalar(select(AssignmentEvent))).event_id
    payload = {"request_id": str(run.request_id), "event_id": str(event_id)}

    botx = SimpleNamespace(reply_message=AsyncMock(return_value=str(uuid.uuid4())))
    message_id = await deliver_assignment_event(portal_world.sessions, botx, payload)
    assert botx.reply_message.await_args.kwargs["body"] == "Готово"
    assert str(message_id) in str(botx.reply_message.return_value)

    botx.reply_message.return_value = None
    with pytest.raises(RuntimeError, match="reply message ID"):
        await deliver_assignment_event(portal_world.sessions, botx, payload)


async def test_deliver_assignment_event_uses_the_test_chat(portal_world):
    from gateway.backend.assignment_delivery import deliver_assignment_event
    from gateway.backend.models import BotTestChat

    chat_id = uuid.uuid4()
    run = await make_delivery_run(portal_world, bot_id=None, chat_id=chat_id)
    async with portal_world.sessions.begin() as session:
        session.add(BotTestChat(
            id=chat_id, internal_bot_id=portal_world.internal.id,
        ))
        session.add(AssignmentEvent(
            request_id=run.request_id, event_id=uuid.uuid4(), sequence=1,
            payload=callback_payload(run, kind="progress", status="running"),
        ))
    async with portal_world.sessions() as session:
        event_id = (await session.scalar(select(AssignmentEvent))).event_id
    message_id = await deliver_assignment_event(portal_world.sessions, object(), {
        "request_id": str(run.request_id), "event_id": str(event_id),
    })
    assert isinstance(message_id, uuid.UUID)

    async with portal_world.sessions.begin() as session:
        await session.delete(await session.get(BotTestChat, chat_id))
        event = await session.get(AssignmentEvent, (run.request_id, event_id))
        event.delivered_message_id = None
    with pytest.raises(ValueError, match="test chat"):
        await deliver_assignment_event(portal_world.sessions, object(), {
            "request_id": str(run.request_id), "event_id": str(event_id),
        })


async def test_record_assignment_delivery_updates_the_run(portal_world):
    from gateway.backend.assignment_delivery import record_assignment_delivery

    run = await make_delivery_run(portal_world)
    message_id = uuid.uuid4()
    async with portal_world.sessions.begin() as session:
        await record_assignment_delivery(session, {
            "request_id": str(uuid.uuid4()), "event_id": str(uuid.uuid4()),
        }, message_id)  # unknown rows are ignored

    pause_id = uuid.uuid4()
    async with portal_world.sessions.begin() as session:
        session.add(AssignmentEvent(
            request_id=run.request_id, event_id=uuid.uuid4(), sequence=1,
            payload=callback_payload(run, kind="question", status="waiting_input", result={
                "text": "Вопрос?", "pause_id": str(pause_id),
                "response_schema": {"type": "boolean"},
            }),
        ))
    async with portal_world.sessions() as session:
        event_id = (await session.scalar(select(AssignmentEvent))).event_id
    payload = {"request_id": str(run.request_id), "event_id": str(event_id)}
    async with portal_world.sessions.begin() as session:
        await record_assignment_delivery(session, payload, message_id)
    async with portal_world.sessions() as session:
        run = await session.get(KopatychRun, run.request_id)
    assert run.pause_id == pause_id and run.question_message_id == message_id
    assert run.response_type == "boolean" and run.last_message_id == message_id

    async with portal_world.sessions.begin() as session:
        session.add(AssignmentEvent(
            request_id=run.request_id, event_id=uuid.uuid4(), sequence=2,
            payload=callback_payload(run, kind="progress", status="running", result={"text": "Шаг"}),
        ))
    async with portal_world.sessions() as session:
        final_event = (await session.scalars(
            select(AssignmentEvent).where(AssignmentEvent.sequence == 2)
        )).one()
    async with portal_world.sessions.begin() as session:
        await record_assignment_delivery(session, {
            "request_id": str(run.request_id), "event_id": str(final_event.event_id),
        }, uuid.uuid4())
    async with portal_world.sessions() as session:
        run = await session.get(KopatychRun, run.request_id)
    assert run.pause_id is None and run.question_message_id is None and run.response_type is None
