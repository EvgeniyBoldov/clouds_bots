"""Run-scoped credentials stored on chats and used for A2A submissions."""
import uuid
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway import db, main
from gateway.backend import run_credentials
from gateway.backend.a2a_run_token import (
    CHAT_RUN_CREDENTIALS_KEY,
    MAX_TASK_CREDENTIALS,
    RunCredentialError,
)
from gateway.backend.integrations import ExternalSystem
from gateway.backend.models import AgentTask, Base, Bot, Chat


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


@pytest.fixture
async def world(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'run-creds.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "secret_encryption_key", Fernet.generate_key().decode())
    bot_id, chat_id = uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with sessions.begin() as session:
        session.add(Bot(
            id=bot_id, name="Bot", cts_url="https://cts.test", secret_key="secret",
        ))
        session.add(Chat(bot_id=bot_id, chat_id=chat_id, chat_type="group"))
    try:
        yield SimpleNamespace(
            engine=engine, sessions=sessions, bot_id=bot_id, chat_id=chat_id,
        )
    finally:
        await engine.dispose()


async def store(world, *, slug="external-system", chat_id=None):
    async with world.sessions.begin() as session:
        await run_credentials.set_chat_run_credential(
            session, bot_id=world.bot_id, chat_id=chat_id or world.chat_id,
            source_slug=slug, auth_type="bearer", payload={"token": f"{slug}-token"},
        )


async def test_set_chat_credential_replaces_the_same_source(world):
    await store(world)
    await store(world)
    await store(world, slug="other")
    async with world.sessions() as session:
        chat = await session.get(Chat, 1)
    assert [item["source_slug"] for item in chat.settings[CHAT_RUN_CREDENTIALS_KEY]] == [
        "external-system", "other",
    ]


async def test_set_chat_credential_validates_input_and_chat(world):
    async with world.sessions.begin() as session:
        with pytest.raises(HTTPException) as missing:
            await run_credentials.set_chat_run_credential(
                session, bot_id=world.bot_id, chat_id=uuid.uuid4(),
                source_slug="source", auth_type="bearer", payload={"token": "x"},
            )
        assert missing.value.status_code == 404

        with pytest.raises(HTTPException) as invalid:
            await run_credentials.set_chat_run_credential(
                session, bot_id=world.bot_id, chat_id=world.chat_id,
                source_slug="source", auth_type="bearer", payload={},
            )
        assert invalid.value.status_code == 422


async def test_set_chat_credential_rejects_damaged_or_crowded_settings(world):
    async with world.sessions.begin() as session:
        chat = await session.get(Chat, 1)
        chat.settings = {CHAT_RUN_CREDENTIALS_KEY: "not-a-list"}
        with pytest.raises(HTTPException) as damaged:
            await run_credentials.set_chat_run_credential(
                session, bot_id=world.bot_id, chat_id=world.chat_id,
                source_slug="source", auth_type="bearer", payload={"token": "x"},
            )
        assert damaged.value.status_code == 422

        chat.settings = {CHAT_RUN_CREDENTIALS_KEY: [{"source_slug": "broken"}]}
        with pytest.raises(HTTPException) as invalid:
            await run_credentials.set_chat_run_credential(
                session, bot_id=world.bot_id, chat_id=world.chat_id,
                source_slug="source", auth_type="bearer", payload={"token": "x"},
            )
        assert invalid.value.status_code == 422
        chat.settings = {}

    for index in range(MAX_TASK_CREDENTIALS):
        await store(world, slug=f"source-{index}")
    async with world.sessions.begin() as session:
        with pytest.raises(HTTPException) as crowded:
            await run_credentials.set_chat_run_credential(
                session, bot_id=world.bot_id, chat_id=world.chat_id,
                source_slug="one-too-many", auth_type="bearer", payload={"token": "x"},
            )
        assert crowded.value.status_code == 422


def test_chat_run_credential_entries_validates_shape():
    assert run_credentials.chat_run_credential_entries({}) is None
    with pytest.raises(RunCredentialError):
        run_credentials.chat_run_credential_entries({CHAT_RUN_CREDENTIALS_KEY: "x"})
    with pytest.raises(RunCredentialError):
        run_credentials.chat_run_credential_entries({CHAT_RUN_CREDENTIALS_KEY: [{"bad": 1}]})


async def task_for(world, **overrides) -> AgentTask:
    values = {
        "task_id": f"task-{uuid.uuid4()}", "conversation_id": str(uuid.uuid4()),
        "internal_bot_id": uuid.uuid4(), "bot_id": world.bot_id,
        "chat_id": world.chat_id, "initiator_huid": str(uuid.uuid4()),
        "text": "question",
    }
    values.update(overrides)
    async with world.sessions.begin() as session:
        task = AgentTask(**values)
        session.add(task)
        await session.flush()
        session.expunge(task)
    return task


async def test_resolve_identity_mail_requires_matching_huid(world, monkeypatch):
    user = uuid.uuid4()
    task = await task_for(world, initiator_huid=str(user), initiator_identity={
        "ad_login": "login", "ad_domain": "corp",
    })

    class Client:
        record = None
        huid_record = None

        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def find_user_by_ad(self, login, domain):
            assert (login, domain) == ("login", "corp")
            return Client.record

        async def find_user_by_huid(self, huid):
            assert huid == user
            return Client.huid_record

    monkeypatch.setattr(run_credentials.botx_client, "BotXClient", Client)
    Client.record = {"user_huid": str(user), "email": " user@example.org "}
    assert await run_credentials.resolve_identity_mail(world.sessions, task) == "user@example.org"

    Client.record = {"user_huid": str(uuid.uuid4()), "email": "other@example.org"}
    assert await run_credentials.resolve_identity_mail(world.sessions, task) is None

    Client.record = {"user_huid": str(user), "email": "not-an-email"}
    assert await run_credentials.resolve_identity_mail(world.sessions, task) is None
    Client.huid_record = {"user_huid": str(user), "emails": [" user@example.org "]}
    assert await run_credentials.resolve_identity_mail(world.sessions, task) == "user@example.org"
    without_ad = await task_for(world, initiator_huid=str(user))
    assert await run_credentials.resolve_identity_mail(world.sessions, without_ad) == "user@example.org"
    Client.huid_record["emails"].append("other@example.org")
    assert await run_credentials.resolve_identity_mail(world.sessions, without_ad) is None

    async with world.sessions.begin() as session:
        (await session.get(Bot, world.bot_id)).secret_key = None
    assert await run_credentials.resolve_identity_mail(world.sessions, task) is None

    async with world.sessions.begin() as session:
        await session.delete(await session.get(Bot, world.bot_id))
    assert await run_credentials.resolve_identity_mail(world.sessions, task) is None


def a2a_client(*, auth_type="bearer", token="portal-token", url="https://portal.test/api/v1/a2a/tasks"):
    system = ExternalSystem(1, "Portal", url, auth_type, token, slug="portal", protocol="a2a")
    return SimpleNamespace(system=system, url=url)


async def test_run_credentials_for_task_covers_chat_scope(world, monkeypatch):
    task = await task_for(world)
    task.bot_id = None
    assert await run_credentials._run_credentials_for_task(
        world.sessions, task, a2a_client(),
    ) is None

    task = await task_for(world)
    assert await run_credentials._run_credentials_for_task(
        world.sessions, task, a2a_client(),
    ) is None

    async with world.sessions.begin() as session:
        (await session.get(Chat, 1)).settings = {}
    assert await run_credentials._run_credentials_for_task(
        world.sessions, task, a2a_client(),
    ) is None

    await store(world)
    entries = await run_credentials._run_credentials_for_task(
        world.sessions, task, a2a_client(),
    )
    assert entries and entries[0]["source_slug"] == "external-system"

    for client in (
        a2a_client(auth_type="none", token=None),
        a2a_client(token=None),
    ):
        with pytest.raises(RunCredentialError):
            await run_credentials._run_credentials_for_task(world.sessions, task, client)


async def test_run_credentials_for_task_uses_the_work_scope(world, monkeypatch):
    task = await task_for(world, work_request_id=uuid.uuid4())
    entries = [{
        "source_slug": "external-system", "auth_type": "bearer",
        "payload": {"token": "work-token"},
    }]

    async def available(*_args, **_kwargs):
        return entries

    monkeypatch.setattr(run_credentials, "credentials_for_submission", available)
    built = await run_credentials._run_credentials_for_task(
        world.sessions, task, a2a_client(),
    )
    assert built and built[0]["source_slug"] == "external-system"

    for client in (
        a2a_client(auth_type="none", token=None),
        a2a_client(token=None),
        a2a_client(url="http://portal.test/api/v1/a2a/tasks"),
    ):
        with pytest.raises(RunCredentialError):
            await run_credentials._run_credentials_for_task(world.sessions, task, client)
