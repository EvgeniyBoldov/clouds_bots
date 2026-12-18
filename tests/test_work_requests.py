"""External work requests: launch validation, credentials and lifecycle."""
import uuid
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main
from gateway.backend.integrations import HandlerRequest
from gateway.backend.models import (
    BotSystemAccess,
    Agent,
    AgentA2ATarget,
    Base,
    Bot,
    ExternalA2AAgent,
    InternalBot,
    Job,
    NotificationIntegration,
    WorkRequest,
)
from gateway.schemas import StartWorkRequest
from gateway.services import work_requests


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


@pytest.fixture
async def work_world(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'work.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "secret_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(main.settings, "external_verify_tls", True)
    bot_id, chat_id = uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions.begin() as session:
        system = NotificationIntegration(
            name="Portal", description="", protocol="a2a",
            outbound_url="https://portal.test/api/v1/a2a/tasks",
            verify_tls=True,
        )
        session.add_all([system, Bot(
            id=bot_id, name="Work", cts_url="https://cts.test", secret_key="bot-secret",
        )])
        await session.flush()
        internal = InternalBot(
            accesses=[BotSystemAccess(system_id=system.id, auth_type="bearer", token="portal-token")],
            name="Work", template_id="change-management", botx_id=bot_id,
        )
        session.add(internal)
        await session.flush()
        agent = Agent(
            name="Agent", internal_bot_id=internal.id, planner_system_id=system.id,
            prompt="",
        )
        session.add(agent)
    async with sessions() as session:
        system = await session.get(NotificationIntegration, system.id)
        internal = await session.get(InternalBot, internal.id)
        agent = await session.scalar(select(Agent))
    yield SimpleNamespace(
        engine=engine, sessions=sessions, bot_id=bot_id, chat_id=chat_id,
        system=system, internal=internal, agent=agent,
        token=SimpleNamespace(id=1, integration_id=system.id, bot_id=bot_id),
    )
    await engine.dispose()


def start_request(**overrides) -> StartWorkRequest:
    body = {
        "launch_key": "launch-1",
        "external_id": "CHG-42",
        "chat_name": "Работы CHG-42",
        "users": [{"mail": "admin@example.org", "role": "admin"}],
        "credentials": [{
            "source_slug": "external-system", "auth_type": "bearer",
            "payload": {"token": "raw-token"},
        }],
    }
    body.update(overrides)
    return StartWorkRequest.model_validate(body)


@pytest.fixture(autouse=True)
def allow_notifications(monkeypatch):
    async def allowed(*_args, **_kwargs):
        return True

    monkeypatch.setattr(work_requests, "allows_notification", allowed)


async def test_start_requires_a_route_scoped_token(work_world, monkeypatch):
    with pytest.raises(HTTPException) as missing:
        await work_requests.start(start_request(), None)
    assert missing.value.status_code == 401

    with pytest.raises(HTTPException) as unscoped:
        await work_requests.start(start_request(), SimpleNamespace(bot_id=None, integration_id=1, id=1))
    assert unscoped.value.status_code == 422

    with pytest.raises(HTTPException) as mismatch:
        await work_requests.start(
            start_request(bot_id=uuid.uuid4()), work_world.token,
        )
    assert mismatch.value.status_code == 403


async def test_start_rejects_an_unauthorized_system(work_world, monkeypatch):
    async def denied(*_args, **_kwargs):
        return False

    monkeypatch.setattr(work_requests, "allows_notification", denied)
    with pytest.raises(HTTPException) as forbidden:
        await work_requests.start(start_request(), work_world.token)
    assert forbidden.value.status_code == 403


async def test_start_validates_the_bot_and_template(work_world):
    async with work_world.sessions.begin() as session:
        (await session.get(Bot, work_world.bot_id)).enabled = False
    with pytest.raises(HTTPException) as disconnected:
        await work_requests.start(start_request(), work_world.token)
    assert disconnected.value.status_code == 404

    async with work_world.sessions.begin() as session:
        bot = await session.get(Bot, work_world.bot_id)
        bot.enabled = True
        (await session.get(InternalBot, work_world.internal.id)).template_id = "echo"
    assert (await work_requests.start(start_request(launch_key="launch-2"), work_world.token))["status"] == "pending"

    async with work_world.sessions.begin() as session:
        internal = await session.get(InternalBot, work_world.internal.id)
        internal.template_id = "change-management"
        internal.groups_enabled = False
    with pytest.raises(HTTPException) as groups:
        await work_requests.start(start_request(launch_key="launch-3"), work_world.token)
    assert groups.value.status_code == 409


@pytest.mark.parametrize(
    ("updates", "detail"),
    [
        ({"protocol": None}, "Bearer A2A"),
        ({"outbound_url": None}, "Bearer A2A"),
        ({"outbound_auth_type": "none"}, "Bearer A2A"),
        ({"outbound_token": None}, "Bearer A2A"),
        ({"outbound_url": "https://portal.test/api?token=x"}, "Invalid A2A"),
        ({"outbound_url": "http://portal.test/api/v1/a2a/tasks"}, "verified HTTPS"),
        ({"verify_tls": False}, "verified HTTPS"),
    ],
)
async def test_start_requires_a_verified_a2a_connection(work_world, updates, detail):
    async with work_world.sessions.begin() as session:
        for key, value in updates.items():
            if key in ("outbound_auth_type", "outbound_token"):
                bot = await session.get(InternalBot, work_world.internal.id)
                setattr(bot.accesses[0], key.removeprefix("outbound_"), value)
            else:
                setattr(await session.get(NotificationIntegration, work_world.system.id), key, value)
    with pytest.raises(HTTPException) as failure:
        await work_requests.start(start_request(), work_world.token)
    assert failure.value.status_code == 409
    assert detail in failure.value.detail


async def test_encrypt_credentials_validates_key_and_payload(monkeypatch):
    monkeypatch.setattr(main.settings, "secret_encryption_key", "")
    with pytest.raises(HTTPException) as unavailable:
        work_requests._encrypt_credentials(start_request())
    assert unavailable.value.status_code == 503

    monkeypatch.setattr(main.settings, "secret_encryption_key", Fernet.generate_key().decode())
    bad = start_request()
    bad.credentials[0].payload = {}
    with pytest.raises(HTTPException) as invalid:
        work_requests._encrypt_credentials(bad)
    assert invalid.value.status_code == 422

    def broken(**_kwargs):
        raise TypeError("cannot serialize")

    monkeypatch.setattr(work_requests, "build_task_credentials", broken)
    with pytest.raises(HTTPException) as broken_key:
        work_requests._encrypt_credentials(start_request())
    assert broken_key.value.status_code == 503


async def test_start_creates_the_chat_job_and_reuses_the_launch(work_world, monkeypatch, caplog):
    monkeypatch.setenv("RUN_CREDENTIAL_TRACE", "1")
    caplog.set_level("INFO", logger="gateway.backend.credential_trace")
    created = await work_requests.start(start_request(), work_world.token)
    assert created["status"] == "pending" and created["chat_id"] is None
    repeated = await work_requests.start(start_request(), work_world.token)
    assert repeated == created

    async with work_world.sessions() as session:
        work = await session.scalar(select(WorkRequest))
        job = await session.scalar(select(Job))
    assert work.external_id == "CHG-42"
    assert job.payload["kind"] == "create_chat"
    assert job.payload["work_request_id"] == str(work.id)
    assert "stage=gateway_work_committed" in caplog.text
    assert f"job_id={job.id} reused=False" in caplog.text
    assert "job_id=None reused=True" in caplog.text
    assert "'source_slug': 'external-system'" in caplog.text
    assert "'token_fp': '" in caplog.text
    assert "raw-token" not in caplog.text

    with pytest.raises(HTTPException) as conflict:
        await work_requests.start(start_request(external_id="CHG-43"), work_world.token)
    assert conflict.value.status_code == 409


async def test_outbound_route_uses_the_agent_planner(work_world):
    other = NotificationIntegration(
        name="Agent portal", description="", protocol="a2a",
        outbound_url="https://agent.test/api/v1/a2a/tasks",
    )
    async with work_world.sessions.begin() as session:
        session.add(other)
        await session.flush()
        bot = await session.get(InternalBot, work_world.internal.id)
        (await session.get(Agent, work_world.agent.id)).planner_system_id = other.id
        bot.accesses.append(BotSystemAccess(system_id=other.id, auth_type="bearer", token="agent-token"))
    async with work_world.sessions() as session:
        internal = await session.get(InternalBot, work_world.internal.id)
        system_id, url = await work_requests._outbound_route(session, internal)
    assert system_id == other.id and url == "https://agent.test/api/v1/a2a/tasks"


async def test_outbound_route_rejects_an_agent_without_a_system(work_world):
    async with work_world.sessions.begin() as session:
        (await session.get(Agent, work_world.agent.id)).planner_system_id = None
    async with work_world.sessions() as session:
        internal = await session.get(InternalBot, work_world.internal.id)
        with pytest.raises(HTTPException) as failure:
            await work_requests._outbound_route(session, internal)
    assert failure.value.status_code == 409


async def test_work_requires_a_slug_when_the_agent_has_two_a2a_systems(work_world):
    async with work_world.sessions.begin() as session:
        bot = await session.get(InternalBot, work_world.internal.id)
        agent = await session.get(Agent, work_world.agent.id)
        agent.planner_system_id = None
        agent.a2a_targets_configured = True
        first = await session.get(NotificationIntegration, work_world.system.id)
        first.slug = "portal"
        second = NotificationIntegration(
            name="Second portal", description="", slug="other", protocol="a2a",
            outbound_url="https://other.test/api/v1/a2a/tasks",
        )
        session.add(second)
        await session.flush()
        bot.accesses.append(BotSystemAccess(system_id=second.id, auth_type="bearer", token="second-token"))
        for system in (first, second):
            target = ExternalA2AAgent(name="Executor", description="", slug="executor", integration_id=system.id)
            session.add(target)
            await session.flush()
            session.add(AgentA2ATarget(agent_id=agent.id, target_id=target.id))
        second_id = second.id
    with pytest.raises(HTTPException, match="a2a_system_slug") as ambiguous:
        await work_requests.start(start_request(), work_world.token)
    assert ambiguous.value.status_code == 409
    result = await work_requests.start(start_request(a2a_system_slug="other"), work_world.token)
    async with work_world.sessions() as session:
        saved = await session.get(WorkRequest, result["request_id"])
        assert saved.a2a_system_id == second_id


async def test_context_for_message_requires_a_group_chat_and_matching_bot(work_world):
    assert await work_requests.context_for_message(HandlerRequest(
        str(work_world.bot_id), str(work_world.chat_id), "personal",
        "user", "message", "text", internal_bot_id=str(work_world.internal.id),
    )) is None
    assert await work_requests.context_for_message(HandlerRequest(
        str(work_world.bot_id), str(work_world.chat_id), "group",
        "user", "message", "text", internal_bot_id=None,
    )) is None

    async with work_world.sessions.begin() as session:
        work = WorkRequest(
            integration_id=work_world.system.id, internal_bot_id=work_world.internal.id,
            bot_id=work_world.bot_id, launch_key="launch", external_id="CHG-42",
            status="active", chat_id=work_world.chat_id, a2a_system_id=work_world.system.id,
            a2a_url="https://portal.test/api/v1/a2a/tasks", parameters={}, members=[],
            credentials="",
        )
        session.add(work)
    context = await work_requests.context_for_message(HandlerRequest(
        str(work_world.bot_id), str(work_world.chat_id), "group",
        "user", "message", "text", internal_bot_id=str(work_world.internal.id),
    ))
    assert context is not None and context.external_id == "CHG-42"

    assert await work_requests.context_for_message(HandlerRequest(
        str(work_world.bot_id), str(work_world.chat_id), "group",
        "user", "message", "text", internal_bot_id=str(uuid.uuid4()),
    )) is None


async def test_close_requires_an_active_work_and_an_authorized_user(work_world):
    group = HandlerRequest(
        str(work_world.bot_id), str(work_world.chat_id), "group",
        "user", "message", "/close", internal_bot_id=str(work_world.internal.id),
    )
    personal = HandlerRequest(
        str(work_world.bot_id), str(work_world.chat_id), "personal",
        "user", "message", "/close", internal_bot_id=str(work_world.internal.id),
    )
    assert "в чате заявки" in await work_requests.close(personal, lambda _members, _user: True)
    assert "уполномоченный" in await work_requests.close(group, lambda _members, _user: False)

    async with work_world.sessions.begin() as session:
        session.add(WorkRequest(
            integration_id=work_world.system.id, internal_bot_id=work_world.internal.id,
            bot_id=work_world.bot_id, launch_key="launch", external_id="CHG-42",
            status="pending", chat_id=work_world.chat_id, a2a_system_id=work_world.system.id,
            a2a_url="https://portal.test/api/v1/a2a/tasks", parameters={}, members=[],
            credentials="",
        ))
    assert "ещё не активны" in await work_requests.close(group, lambda _members, _user: True)

    async with work_world.sessions.begin() as session:
        (await session.scalar(select(WorkRequest))).status = "closed"
    assert "уже закрыты" in await work_requests.close(group, lambda _members, _user: True)

    async with work_world.sessions.begin() as session:
        (await session.scalar(select(WorkRequest))).status = "active"
    assert await work_requests.close(group, lambda members, user: user == "user") == "Работы закрыты."
    async with work_world.sessions() as session:
        work = await session.scalar(select(WorkRequest))
    assert work.status == "closed" and work.closed_at is not None


async def test_context_for_message_ignores_a_lookalike_uuid(work_world):
    async with work_world.sessions.begin() as session:
        session.add(WorkRequest(
            integration_id=work_world.system.id, internal_bot_id=work_world.internal.id,
            bot_id=work_world.bot_id, launch_key="launch", external_id="CHG-42",
            status="active", chat_id=work_world.chat_id, a2a_system_id=work_world.system.id,
            a2a_url="https://portal.test/api/v1/a2a/tasks", parameters={}, members=[],
            credentials="",
        ))
    request = HandlerRequest(
        str(work_world.bot_id), str(work_world.chat_id), "group",
        "user", "message", "text", internal_bot_id="not-a-uuid",
    )
    with pytest.raises(ValueError):
        await work_requests.context_for_message(request)


async def make_work(work_world, **overrides) -> WorkRequest:
    from gateway.backend import secrets

    values = {
        "integration_id": work_world.system.id,
        "internal_bot_id": work_world.internal.id,
        "bot_id": work_world.bot_id,
        "launch_key": f"launch-{uuid.uuid4()}",
        "external_id": "CHG-CREDS",
        "status": "active",
        "chat_id": uuid.uuid4(),
        "a2a_system_id": work_world.system.id,
        "a2a_url": "https://portal.test/api/v1/a2a/tasks",
        "parameters": {}, "members": [],
        "credentials": secrets.encrypt("[]"),
    }
    values.update(overrides)
    async with work_world.sessions.begin() as session:
        work = WorkRequest(**values)
        session.add(work)
        await session.flush()
        session.expunge(work)
    return work


def task_for(work_world, work: WorkRequest) -> SimpleNamespace:
    return SimpleNamespace(
        work_request_id=work.id, bot_id=work_world.bot_id,
        internal_bot_id=work_world.internal.id, chat_id=work.chat_id,
    )


async def test_credentials_for_submission_returns_the_stored_entries(work_world):
    from gateway.backend.work_requests import credentials_for_submission

    entries = [{
        "source_slug": "external-system", "auth_type": "bearer",
        "payload": {"token": "work-token"},
    }]
    import json

    from gateway.backend import secrets

    work = await make_work(work_world, credentials=secrets.encrypt(json.dumps(entries)))
    assert await credentials_for_submission(
        work_world.sessions, task_for(work_world, work),
        work_world.system.id, work.a2a_url,
    ) == entries


async def test_credentials_for_submission_rejects_broken_bindings(work_world):
    from gateway.backend.work_requests import credentials_for_submission

    work = await make_work(work_world)
    system_id, url = work_world.system.id, work.a2a_url
    missing = SimpleNamespace(work_request_id=uuid.uuid4())
    with pytest.raises(Exception, match="Работы завершены"):
        await credentials_for_submission(work_world.sessions, missing, system_id, url)

    for overrides in ({"status": "closed"}, {"bot_id": uuid.uuid4()}):
        other = await make_work(work_world, **overrides)
        with pytest.raises(Exception, match="Работы завершены"):
            await credentials_for_submission(
                work_world.sessions, task_for(work_world, other), system_id, url,
            )

    for wrong_system, wrong_url in ((9999, url), (system_id, "https://other.test")):
        with pytest.raises(Exception, match="Подключение A2A не разрешено"):
            await credentials_for_submission(
                work_world.sessions, task_for(work_world, work), wrong_system, wrong_url,
            )


async def test_credentials_for_submission_rejects_damaged_storage(work_world, monkeypatch):
    from sqlalchemy import text

    from gateway.backend import secrets
    from gateway.backend.work_requests import credentials_for_submission

    work = await make_work(work_world)
    arguments = (work_world.sessions, task_for(work_world, work), work_world.system.id, work.a2a_url)

    async with work_world.sessions.begin() as session:
        await session.execute(text("UPDATE work_requests SET credentials = 'plain'"))
    with pytest.raises(Exception, match="Креденшелы работ недоступны"):
        await credentials_for_submission(*arguments)

    work = await make_work(work_world, credentials="fernet:payload")
    for value in ("[]", "{}", "not-json"):
        monkeypatch.setattr(secrets, "decrypt", lambda _value, value=value: value)
        with pytest.raises(Exception, match="Креденшелы работ недоступны"):
            await credentials_for_submission(
                work_world.sessions, task_for(work_world, work),
                work_world.system.id, work.a2a_url,
            )

    def broken(_value):
        raise RuntimeError("wrong key")

    monkeypatch.setattr(secrets, "decrypt", broken)
    with pytest.raises(Exception, match="Креденшелы работ недоступны"):
        await credentials_for_submission(
            work_world.sessions, task_for(work_world, work),
            work_world.system.id, work.a2a_url,
        )
