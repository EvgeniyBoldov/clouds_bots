"""Agent runtime tests (CLOUDS_TZ.md): durable queue, per-dialog ordering, the three wake
reasons, A2A result handling, delivery across a restart, bounded LLM retries and the admin API."""

import asyncio
import base64
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from prometheus_client import REGISTRY
from pybotx import (
    BotXMethodCallbackNotFoundError,
    CallbackNotReceivedError,
    InvalidBotXStatusCodeError,
)
from pybotx.auth import build_botx_jwt_v2
from pybotx.models.message.incoming_message import BotAPIIncomingMessage
from pybotx.models.method_callbacks import BotAPIMethodFailedCallback
from sqlalchemy import event, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import undefer

from gateway import db, main, worker
from gateway.backend import (
    a2a,
    a2a_run_token,
    agent_confirmations,
    agent_delivery,
    agent_events,
    agent_llm,
    agent_locks,
    agent_passes,
    agent_worker,
    agents,
    assignment_delivery,
    assignment_polling,
    botx_client,
    http_clients,
    integrations,
)
from gateway.backend.bot import account_provider, incoming_message, make_bot
from gateway.backend.integrations import ExternalSystem, HandlerRequest
from gateway.backend.llm_client import LLMErrorCode, LLMOutputError, LLMProviderError
from gateway.backend.models import (
    Agent,
    AgentA2ATarget,
    AgentAction,
    AgentConfirmation,
    AgentConversation,
    AgentEvent,
    AgentLLM,
    AgentMessage,
    AgentPass,
    AgentPromptRevision,
    AgentResult,
    AgentTask,
    Base,
    Bot,
    Chat,
    ExternalA2AAgent,
    InboundEvent,
    InternalBot,
    Job,
    KopatychRun,
    Message,
    NotificationIntegration,
    NotificationRoute,
    NotificationToken,
    UserGrant,
    WorkRequest,
)
from gateway.backend.portal import AssignmentCallback, PortalEvent
from gateway.bots.base import BaseBot
from gateway.routers import inbound
from gateway.runtime import dispatch, jobs
from gateway.services.bots import bot_account
from gateway.services.messages import clear_chat_history


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


def aware(value: datetime | None) -> datetime | None:
    return None if value is None else value.replace(tzinfo=UTC)


def in_an_hour() -> str:
    return (datetime.now(UTC) + timedelta(hours=1)).isoformat()


def llm_outage() -> LLMProviderError:
    return LLMProviderError(LLMErrorCode.UPSTREAM, "LLM provider is unavailable", True)


class ScriptedLLM:
    """Stands in for the model: returns queued decisions (or raises them) and records requests."""

    model = "test-model"

    def __init__(self, *decisions):
        self.queue = list(decisions)
        self.calls: list[list[dict[str, str]]] = []

    async def structured(self, messages, schema, *, log_context=None):
        self.calls.append(messages)
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def envelope(self, index: int) -> dict:
        return json.loads(self.calls[index][-1]["content"])

    def transcript(self, index: int) -> list[tuple[str, str]]:
        return [(message["role"], message["content"]) for message in self.calls[index][1:-1]]

    def system_prompt(self, index: int) -> str:
        return self.calls[index][0]["content"]


class FakeBotX:
    def __init__(self):
        self.sent = []
        self.edits = []

    async def send_message(self, *, bot_id, chat_id, body, bubbles=None, wait_callback=True, callback_timeout=None):
        message_id = uuid4()
        self.sent.append(SimpleNamespace(
            method="send", bot_id=bot_id, chat_id=chat_id, sync_id=None, body=body, message_id=message_id, bubbles=bubbles,
        ))
        return message_id

    async def wait_botx_method_callback(self, sync_id):
        return SimpleNamespace(status="ok")

    async def edit_message(self, *, bot_id, sync_id, body, bubbles):
        self.edits.append(SimpleNamespace(bot_id=bot_id, sync_id=sync_id, body=body, bubbles=list(bubbles)))

    async def reply_message(self, *, bot_id, sync_id, body, metadata):
        message_id = uuid4()
        self.sent.append(SimpleNamespace(
            method="reply", bot_id=bot_id, chat_id=None, sync_id=sync_id, body=body, message_id=message_id,
        ))
        return message_id


class FakeCTS:
    """``BotXClient`` replacement for the initiator-mail lookup."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.lookups: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def find_user_by_ad(self, login, domain):
        self.lookups.append((login, domain))


class FakePortal:
    """Pochemuchka's ``POST /api/v1/a2a/tasks`` with the CONTRACT.md validation and idempotency."""

    def __init__(self):
        self.requests: list[dict] = []
        self.accepted: dict[str, str] = {}
        self.linked: set[str] = set()
        self.scripted: list[httpx.Response] = []
        self.routes = {"/api/v1/a2a/tasks": "portal-token"}
        self.connector = "clouds:express"
        self.auth_type = "bearer"
        self.received_paths: list[str] = []
        self.polls: list[str] = []
        self.poll_responses: list[httpx.Response] = []
        self.supports_confirmation = False
        self.supports_input = False
        self.response_requests: list[dict] = []
        self.response_outcomes: list[httpx.Response | Exception] = []
        self.decisions: dict[str, dict] = {}
        # Decrypted run credentials per accepted task, like the portal's admission boundary.
        self.run_credentials: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        is_response = request.url.path.endswith("/responses")
        if is_response:
            path, _, task_id = request.url.path.removesuffix("/responses").rpartition("/")
        elif request.method == "GET":
            path, _, task_id = request.url.path.rpartition("/")
        else:
            path, task_id = request.url.path, ""
        assert path in self.routes, request.url
        if self.auth_type == "bearer":
            assert request.headers["Authorization"] == f"Bearer {self.routes[path]}"
        else:
            assert "Authorization" not in request.headers
            assert request.headers.get("X-API-Key") == self.routes[path]
        assert request.headers.get("X-Assignment-Connector") == self.connector
        if is_response:
            assert task_id in self.accepted and request.method == "POST"
            body = json.loads(request.content)
            task = json.loads(self.accepted[task_id])
            if type(body["value"]) is bool:
                assert task.get("allow_confirmation") is True
            else:
                assert task.get("allow_input") is True
                assert isinstance(body["value"], str) and 0 < len(body["value"].strip()) <= a2a.A2A_INPUT_MAX_CHARS
            self.response_requests.append({"task_id": task_id, **body})
            scripted = self.response_outcomes.pop(0) if self.response_outcomes else None
            if isinstance(scripted, httpx.Response):
                return scripted
            stored = self.decisions.setdefault(body["event_id"], body)
            assert stored == body
            if isinstance(scripted, Exception):
                raise scripted
            return httpx.Response(202, json={"task_id": task_id})
        if request.method == "GET":
            self.polls.append(task_id)
            if self.poll_responses:
                return self.poll_responses.pop(0)
            task = self.accepted.get(task_id)
            if task is None:
                return httpx.Response(404)
            return httpx.Response(200, json={
                "task_id": task_id, "conversation_id": json.loads(task)["conversation_id"], "status": "queued",
            })
        body = json.loads(request.content)
        self.requests.append(body)
        self.received_paths.append(request.url.path)
        if self.scripted:
            return self.scripted.pop(0)
        refusal = self._refusal(body)
        if refusal:
            return httpx.Response(refusal[0], json={"detail": {"code": refusal[1], "message": refusal[2]}})
        return httpx.Response(202, json={"task_id": body["task_id"]})

    def _refusal(self, body: dict) -> tuple[int, str, str] | None:
        fields = {"task_id", "conversation_id", "source", "user", "data", "agent", "credentials"}
        if self.supports_confirmation:
            fields.add("allow_confirmation")
        if self.supports_input:
            fields.add("allow_input")
        if set(body) - fields:
            return 422, "validation_error", "extra fields are forbidden"
        for key in ("task_id", "conversation_id"):
            value = body.get(key)
            if not isinstance(value, str) or not 1 <= len(value) <= 255 or " " in value:
                return 422, "validation_error", f"bad {key}"
        if "agent" in body and (not isinstance(body["agent"], str) or not body["agent"].strip()):
            return 422, "validation_error", "bad agent"
        expected_source = {"type": "clouds", "id": "express"} if self.connector else None
        if body.get("source") != expected_source or not body["user"].get("clouds"):
            return 403, "initiator_required", "user.clouds is required"
        text = body["data"].get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 20000:
            return 422, "validation_error", "data.text must be 1..20000 non-blank symbols"
        refusal = self._check_credentials(body)
        if refusal:
            return refusal
        # The portal excludes credentials from the stored task identity: a retry
        # with a refreshed token re-confirms the same task with HTTP 202.
        canonical = json.dumps(
            {key: value for key, value in body.items() if key != "credentials"},
            sort_keys=True, ensure_ascii=False,
        )
        previous = self.accepted.get(body["task_id"])
        if previous is not None and previous != canonical:
            return 409, "task_conflict", "task_id already used with different content"
        if body["user"]["clouds"] not in self.linked and not body["user"].get("mail"):
            return 403, "identity_not_linked", "initiator mail required"
        self.accepted[body["task_id"]] = canonical
        return None

    def _check_credentials(self, body: dict) -> tuple[int, str, str] | None:
        """Decrypt and check the CONTRACT.md credentials field, like the portal's admission."""
        credentials = body.get("credentials")
        if credentials is None:
            return None
        if self.auth_type != "bearer":
            return 422, "validation_error", "task credentials require an integration principal"
        if not isinstance(credentials, list) or not 1 <= len(credentials) <= 16:
            return 422, "validation_error", "credentials must be a list of 1..16"
        integration_token = self.routes["/api/v1/a2a/tasks"]
        seen: set[str] = set()
        decrypted: list[dict] = []
        for item in credentials:
            if not isinstance(item, dict) or set(item) != {"source_slug", "auth_type", "token"}:
                return 422, "validation_error", "bad credential entry"
            if item["source_slug"] in seen:
                return 422, "validation_error", f"duplicate source_slug {item['source_slug']!r}"
            seen.add(item["source_slug"])
            try:
                payload = a2a_run_token.decrypt_run_credential(
                    integration_token=integration_token, task_id=body["task_id"], blob=item["token"],
                )
            except a2a_run_token.RunCredentialError:
                return 422, "validation_error", "run credential decryption failed"
            decrypted.append({
                "source_slug": item["source_slug"], "auth_type": item["auth_type"], "payload": payload,
            })
        self.run_credentials.append({"task_id": body["task_id"], "credentials": decrypted})
        return None


class FakeLLMEndpoint:
    """OpenAI-compatible ``POST /chat/completions`` answering with scripted content."""

    def __init__(self):
        self.requests: list[dict] = []
        self.scripted: list[httpx.Response] = []
        self.content = json.dumps({"message": "ответ модели", "next_wake_at": None, "task": None})

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions"), request.url
        self.requests.append({
            "url": str(request.url), "headers": dict(request.headers), "body": json.loads(request.content),
        })
        if self.scripted:
            return self.scripted.pop(0)
        return httpx.Response(200, json={
            "model": "served-model", "usage": {"total_tokens": 7},
            "choices": [{"message": {"role": "assistant", "content": self.content}, "finish_reason": "stop"}],
        })


@pytest.fixture
async def world(monkeypatch, tmp_path):
    db_path = tmp_path / "agents.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")

    @event.listens_for(engine.sync_engine, "connect")
    def sqlite_pragmas(dbapi_connection, _record):
        # Concurrent registration waits for the writer instead of failing, and ON DELETE
        # CASCADE rules behave as they do on PostgreSQL.
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "Session", sessions)
    monkeypatch.setattr(main.settings, "admin_token", "admin-secret")
    monkeypatch.setattr(main.settings, "worker_poll_seconds", 0.01)
    monkeypatch.setattr(main.settings, "agent_llm_max_attempts", 3)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda delay: real_sleep(min(delay, 0)))

    async def no_name_lookup(session_factory, bot_id, user_huid):
        # The default route has no CTS; a dedicated test covers the lookup itself.
        return None

    monkeypatch.setattr(agents, "lookup_display_name", no_name_lookup)

    portal = FakePortal()
    llm_endpoint = FakeLLMEndpoint()

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "portal.test":
            return portal.handler(request)
        return llm_endpoint.handler(request)

    real_client = httpx.AsyncClient

    def patched_client(**kwargs):
        if kwargs.get("transport") is None:
            kwargs["transport"] = httpx.MockTransport(route)
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched_client)

    bot_id, chat_a, chat_b, user_a, user_b = [uuid4() for _ in range(5)]
    portal.linked.update({str(user_a), str(user_b)})
    async with sessions.begin() as session:
        system = NotificationIntegration(
            name="Почемучка", description="",
            outbound_url="https://portal.test/api/v1/a2a/tasks",
            outbound_auth_type="bearer", outbound_token="portal-token",
            a2a_source="clouds:express",
        )
        session.add_all([system, Bot(id=bot_id, name="Агент", cts_url="https://cts.test", secret_key="cts-secret")])
        await session.flush()
        internal = InternalBot(
            name="Агент", template_id="agent", botx_id=bot_id, external_system_id=system.id,
        )
        session.add(internal)
        await session.flush()
        agent = Agent(
            name="Помощник", internal_bot_id=internal.id, external_system_id=system.id,
            prompt="Ты — помощник команды.", prompt_revision=1, updated_by="admin",
        )
        session.add(agent)
        await session.flush()
        session.add(AgentPromptRevision(agent_id=agent.id, revision=1, prompt=agent.prompt, author="admin"))
    yield SimpleNamespace(
        engine=engine, sessions=sessions, db_path=db_path, bot_id=bot_id, chat_a=chat_a, chat_b=chat_b,
        user_a=str(user_a), user_b=str(user_b), internal=internal, agent_id=agent.id, system_id=system.id,
        portal=portal, llm_endpoint=llm_endpoint, botx=FakeBotX(),
    )
    await engine.dispose()


def message(world, chat_id, text, *, user=None, message_id=None, reply=None, identity=None) -> bool:
    return agents.record_message_event(
        world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
        chat_id=chat_id, chat_type="personal", user_id=user or world.user_a, message_id=str(message_id or uuid4()),
        text=text, reply=reply, identity=identity,
    )


async def process(world, llm, botx=None, *, passes=1):
    for _ in range(passes):
        assert await agents.process_next_event(world.sessions, llm), "no due event to process"
    if botx is not None:
        while await agents.deliver_next_action(world.sessions, botx):
            pass


async def deliver_all(world, botx):
    while await agents.deliver_next_action(world.sessions, botx):
        pass


async def fire_timers(world, sessions=None):
    async with (sessions or world.sessions).begin() as session:
        await session.execute(update(AgentEvent).where(AgentEvent.kind == "timer").values(
            not_before=datetime.now(UTC) - timedelta(seconds=1),
        ))


async def make_actions_due(world, sessions=None):
    async with (sessions or world.sessions).begin() as session:
        await session.execute(update(AgentAction).where(AgentAction.status == "pending").values(
            next_attempt_at=datetime.now(UTC) - timedelta(seconds=1),
        ))


async def fetch(session, model, *criteria):
    return list((await session.scalars(select(model).where(*criteria))).all())


async def one(session, model, *criteria):
    rows = await fetch(session, model, *criteria)
    assert len(rows) == 1, f"expected one {model.__name__}, got {len(rows)}"
    return rows[0]


def admin_client():
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        headers={"X-Admin-Token": "admin-secret"},
    )


async def issue_token(world, system_id, purpose) -> str:
    async with admin_client() as admin:
        response = await admin.post(
            f"/api/v1/admin/notification-integrations/{system_id}/tokens", json={"purpose": purpose},
        )
        assert response.status_code == 201, response.text
        return response.json()["token"]


async def delegate(world, text="задача", **kwargs) -> tuple[ScriptedLLM, AgentTask]:
    """One message whose decision delegates ``text``; returns the LLM script and the stored task."""
    llm = ScriptedLLM({"message": "Спрошу.", "task": {"text": text}}, {"message": "Понял."})
    await message(world, world.chat_a, "сделай", **kwargs)
    await process(world, llm)
    async with world.sessions() as session:
        task = await one(session, AgentTask)
    return llm, task


async def test_clear_in_admin_test_chat_removes_chat_and_agent_transcripts(world):
    root = f"/api/v1/admin/internal-bots/{world.internal.id}/test-chats"
    async with admin_client() as admin:
        created = await admin.post(root)
        assert created.status_code == 201, created.text
        chat_id = UUID(created.json()["chat_id"])
        url = f"{root}/{chat_id}"

        async def send(text):
            response = await admin.post(f"{url}/messages", json={"text": text})
            assert response.status_code == 202, response.text
            execution = await jobs._claim(world.sessions)
            async with world.sessions() as session:
                await jobs._run_test_message(execution, session, world.botx, world.sessions)
            async with world.sessions() as session:
                await jobs._persist(session, execution, jobs.JobOutcome("completed"))

        await send("старый вопрос")
        await message(world, world.chat_b, "другой чат")
        await process(world, ScriptedLLM({"message": "старый ответ"}), world.botx)
        assert [item["text"] for item in (await admin.get(url)).json()["messages"]] == [
            "старый вопрос", "старый ответ",
        ]

        await send("/clear")
        result = (await admin.get(url)).json()
        assert [item["text"] for item in result["messages"]] == [
            "История чата на платформе очищена.",
        ]
        assert result["pending"] is False

        async with world.sessions() as session:
            assert [row.body for row in await fetch(session, AgentMessage)] == ["другой чат"]
            assert len(await fetch(session, Message, Message.chat_id == chat_id)) == 1


async def test_personal_clear_retries_only_its_job_and_blocks_old_context(world, monkeypatch):
    async def admit_reply(_session_factory, request):
        if request.command == "/clear" and request.metadata["is_reply_to_bot"]:
            pytest.fail("/clear must not be treated as an answer to an A2A question")

    monkeypatch.setattr(agent_confirmations, "admit_a2a_reply", admit_reply)

    async def enqueue(text, *, reply=None):
        message_id = str(uuid4())
        command = "/clear" if text == "/clear" else None
        async with world.sessions.begin() as session:
            session.add(InboundEvent(
                bot_id=world.bot_id, chat_id=world.chat_a, message_id=message_id, payload={},
            ))
            job = Job(bot_id=world.bot_id, chat_id=world.chat_a, payload={
                "kind": "message", "text": text, "command": command, "sender_id": world.user_a,
                "sender_name": "Пользователь", "message_id": message_id, "reply": reply,
                "is_reply_to_bot": reply is not None,
                "retain_content": False,
            })
            session.add(job)
            await session.flush()
        return jobs.JobExecution(job.id, world.bot_id, world.chat_a, job.payload, 1)

    async def run(execution):
        async with world.sessions() as session:
            await jobs._run_template_message(execution, session, world.botx, world.sessions)
        return execution.output

    old = await enqueue("старая история")
    await run(old)
    delayed = await enqueue("отложенное сообщение")
    clear = await enqueue("/clear", reply={"message_id": str(uuid4()), "author_id": str(world.bot_id)})
    confirmation = await run(clear)
    assert confirmation == "История чата на платформе очищена."
    await run(delayed)
    assert not await agents.record_message_event(
        world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id,
        bot_id=world.bot_id, chat_id=world.chat_a, chat_type="personal", user_id=world.user_a,
        message_id=delayed.payload["message_id"], text=delayed.payload["text"], job_id=delayed.job_id,
    )
    quoted = await enqueue("новый вопрос", reply={
        "message_id": old.payload["message_id"], "body": old.payload["text"],
    })
    await run(quoted)
    async with world.sessions.begin() as session:
        receipt = await one(session, InboundEvent, InboundEvent.message_id == clear.payload["message_id"])
        await session.delete(receipt)
    assert await run(clear) == confirmation
    llm = ScriptedLLM({})
    await process(world, llm, passes=2)
    assert llm.transcript(0) == []
    assert "reply_to" not in llm.envelope(0)["wake"]
    async with world.sessions() as session:
        assert [row.body for row in await fetch(session, AgentMessage)] == ["новый вопрос"]
    assert await run(await enqueue("/clear")) == confirmation
    async with world.sessions() as session:
        assert not await fetch(session, AgentMessage)


# --------------------------------------------------------------------------------------
# Acceptance (CLOUDS_BFT.md): two dialogs of one bot, all three wake reasons, delegation
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("configured", "reason"), [
    (False, "model_returned_no_task"),
    (True, "no_allowed_targets"),
])
async def test_a2a_logs_when_model_only_returns_a_message(world, caplog, configured, reason):
    caplog.set_level(logging.INFO, logger=agents.logger.name)
    async with world.sessions.begin() as session:
        agent = await session.get(Agent, world.agent_id)
        agent.a2a_targets_configured = configured
    await message(world, world.chat_a, "Поставь задачу")
    llm = ScriptedLLM({"message": "Invalid credentials", "task": None})
    await process(world, llm, world.botx)
    assert world.botx.sent[-1].body == "Invalid credentials"
    assert not world.portal.requests
    assert "A2A task not queued" in caplog.text and f"reason={reason}" in caplog.text
    assert "A2A submission started" not in caplog.text
    async with world.sessions() as session:
        assert not await fetch(session, AgentTask)


async def test_agent_answers_two_dialogs_delegates_and_wakes_on_all_three_reasons(world, caplog):
    caplog.set_level(logging.INFO, logger=agents.logger.name)
    wake_at = in_an_hour()
    llm = ScriptedLLM(
        {"message": "Сейчас спрошу Почемучку.", "task": {"text": "Сколько VPN-подключений было вчера?"}},
        {"message": "Привет! Чем помочь?"},
        {"message": "Вчера было 12 подключений.", "next_wake_at": wake_at},
        {"message": "Нужно ли что-то ещё по VPN?"},
    )
    first_message, second_message = uuid4(), uuid4()
    # Ingress: the registered template records the event and answers nothing immediately.
    assert await dispatch.dispatch_queued_message(world.internal, world.bot_id, world.chat_a, {
        "text": "Сколько VPN-подключений было вчера?", "message_id": str(first_message),
        "sender_id": world.user_a, "sender_ad_login": "alice", "sender_ad_domain": "corp",
    }) == ""
    assert await message(world, world.chat_b, "Привет", user=world.user_b, message_id=second_message)
    assert world.botx.sent == [] and world.portal.requests == []

    await process(world, llm, world.botx, passes=2)

    # Wake 1 — a new user message, seen with the pinned prompt and no open tasks.
    assert llm.system_prompt(0).startswith("Ты — помощник команды.\n\n")
    assert llm.envelope(0)["wake"] == {
        "kind": "message", "text": "Сколько VPN-подключений было вчера?",
        "chat_type": "personal", "message_id": str(first_message),
    }
    assert llm.envelope(0)["sender"] == {"huid": world.user_a, "name": None}
    assert llm.envelope(0)["tasks"] == [] and "now" in llm.envelope(0)
    # The second dialog is independent and gets its own wake.
    assert llm.envelope(1)["wake"]["text"] == "Привет"
    assert llm.envelope(1)["sender"]["huid"] == world.user_b

    # Replies go to the dialog that woke the agent, in thread under its last message.
    assert [(sent.sync_id, sent.body) for sent in world.botx.sent] == [
        (first_message, "Сейчас спрошу Почемучку."), (second_message, "Привет! Чем помочь?"),
    ]
    assert all(sent.bot_id == world.bot_id and sent.method == "reply" for sent in world.botx.sent)

    # Delegation follows CONTRACT.md: one task, submitted once, on behalf of the initiator.
    assert len(world.portal.requests) == 1
    payload = world.portal.requests[0]
    conv_a = f"{world.bot_id}:{world.chat_a}"
    assert payload["task_id"].startswith("task-") and " " not in payload["task_id"]
    assert payload["conversation_id"] == conv_a
    assert payload["source"] == {"type": "clouds", "id": "express"}
    assert "reply_to" not in payload
    assert payload["user"] == {"clouds": world.user_a, "ad_login": "alice", "ad_domain": "corp"}
    assert payload["data"] == {"text": "Сколько VPN-подключений было вчера?", "timezone": "Europe/Moscow"}

    async with world.sessions() as session:
        task = await one(session, AgentTask)
        assert f"A2A task queued pass_id={task.pass_id}" in caplog.text
        assert f"A2A submission started pass_id={task.pass_id}" in caplog.text
        assert "A2A request POST https://portal.test/api/v1/a2a/tasks" in caplog.text
        assert f"A2A submission recorded pass_id={task.pass_id}" in caplog.text
        assert "reason=model_returned_no_task" in caplog.text
        assert task.status == "submitted" and task.initiator_huid == world.user_a
        assert task.conversation_id == conv_a and task.external_system_id == world.system_id
        assert task.initiator_identity == {"ad_login": "alice", "ad_domain": "corp"}
        passes = await fetch(session, AgentPass)
        assert [p.status for p in passes] == ["decision_saved", "decision_saved"]
        assert all(p.prompt_revision == 1 and p.model == "test-model" and p.attempts == 1 for p in passes)
        assert passes[0].decision == {
            "message": "Сейчас спрошу Почемучку.", "next_wake_at": None,
            "task": {"text": "Сколько VPN-подключений было вчера?"},
        }
        actions = await fetch(session, AgentAction, AgentAction.pass_id == passes[0].id)
        assert [(a.kind, a.status) for a in actions] == [
            ("send_message", "completed"), ("submit_task", "completed"), ("poll_task", "pending"),
        ]
        assert actions[0].dedup_key == f"send:{passes[0].id}" and actions[1].dedup_key == f"task:{task.task_id}"
        assert actions[0].delivered_message_id == world.botx.sent[0].message_id
        outgoing = await one(session, AgentMessage, AgentMessage.direction == "outgoing",
                             AgentMessage.pass_id == passes[0].id)
        assert outgoing.message_id == world.botx.sent[0].message_id and outgoing.event_id is None
        conversation_a = await session.get(AgentConversation, conv_a)
        conversation_b = await session.get(AgentConversation, f"{world.bot_id}:{world.chat_b}")
        assert conversation_a.next_wake_at is None and conversation_a.schedule_version == 1
        assert conversation_b.initiator_huid == world.user_b and conversation_b.reply_to_message_id is not None
    assert not await agents.process_next_event(world.sessions, llm)

    # Wake 2 — the A2A result of the delegated task.
    token = await issue_token(world, world.system_id, "a2a_results")
    async with admin_client() as admin:
        response = await admin.post("/api/v1/a2a/results", json={
            "event_id": "evt-1", "task_id": task.task_id, "conversation_id": conv_a,
            "status": "succeeded", "result": {"text": "Вчера было 12 VPN-подключений."},
        }, headers={"Authorization": f"Bearer {token}", "X-Assignment-Connector": "clouds:express"})
        assert response.status_code == 204 and response.headers["Cache-Control"] == "no-store"
    await process(world, llm, world.botx)
    assert llm.envelope(2)["wake"] == {
        "kind": "result", "task_id": task.task_id, "status": "succeeded",
        "result": {"text": "Вчера было 12 VPN-подключений."},
    }
    assert llm.envelope(2)["tasks"][0]["status"] == "succeeded"
    assert llm.transcript(2) == [
        ("user", "Сколько VPN-подключений было вчера?"), ("assistant", "Сейчас спрошу Почемучку."),
    ]
    assert (world.botx.sent[-1].sync_id, world.botx.sent[-1].body) == (
        first_message, "Вчера было 12 подключений.",
    )
    async with world.sessions() as session:
        conversation_a = await session.get(AgentConversation, conv_a)
        assert aware(conversation_a.next_wake_at) == datetime.fromisoformat(wake_at)
        assert conversation_a.schedule_version == 2 and conversation_a.initiator_huid == world.user_a
        stored = await session.get(AgentTask, task.id)
        assert stored.result == {"result": {"text": "Вчера было 12 VPN-подключений."}}
        assert stored.finished_at is not None
        timer = await one(session, AgentEvent, AgentEvent.kind == "timer")
        assert timer.status == "pending" and timer.payload == {
            "schedule_version": 2, "wake_at": datetime.fromisoformat(wake_at).isoformat(),
            "initiator_huid": world.user_a, "initiator_name": None, "timezone": None,
            "reply_to_message_id": str(first_message), "identity": {"ad_login": "alice", "ad_domain": "corp"},
        }
        assert timer.source_key == f"timer:{conv_a}:2"
    assert not await agents.process_next_event(world.sessions, llm)  # not due yet

    # Wake 3 — the timer planned by the previous decision.
    await fire_timers(world)
    await process(world, llm, world.botx)
    assert llm.envelope(3)["wake"]["kind"] == "timer"
    assert llm.envelope(3)["sender"]["huid"] == world.user_a
    assert llm.envelope(3)["tasks"][0]["status"] == "succeeded"
    assert llm.transcript(3)[-2:] == [
        ("assistant", "Сейчас спрошу Почемучку."), ("assistant", "Вчера было 12 подключений."),
    ]
    assert (world.botx.sent[-1].sync_id, world.botx.sent[-1].body) == (
        first_message, "Нужно ли что-то ещё по VPN?",
    )
    async with world.sessions() as session:
        conversation_a = await session.get(AgentConversation, conv_a)
        assert conversation_a.next_wake_at is None and conversation_a.schedule_version == 3
        events = await fetch(session, AgentEvent)
        assert [e.kind for e in events] == ["message", "message", "result", "timer"]
        assert all(e.status == "done" and e.processed_at is not None for e in events)
    # Dialog B received exactly its own reply and nothing else.
    assert [sent.sync_id for sent in world.botx.sent].count(second_message) == 1
    assert len(world.botx.sent) == 4
    assert len(world.portal.requests) == 1


# --------------------------------------------------------------------------------------
# Durability guarantees from CLOUDS_TZ.md
# --------------------------------------------------------------------------------------


async def test_concurrent_messages_are_registered_once_and_processed_in_dialog_order(world):
    first, second = uuid4(), uuid4()
    registered = await asyncio.gather(
        message(world, world.chat_a, "первое", message_id=first),
        message(world, world.chat_a, "второе", message_id=second),
        message(world, world.chat_a, "первое", message_id=first),  # the same message delivered twice
    )
    assert sorted(registered) == [False, True, True]
    async with world.sessions() as session:
        events = await fetch(session, AgentEvent)
        assert [e.payload["text"] for e in events] == ["первое", "второе"]
        assert [m.body for m in await fetch(session, AgentMessage)] == ["первое", "второе"]
        assert events[0].source_key == f"message:{world.bot_id}:{first}"
        events[0].status, events[0].locked_at, events[0].lock_token = "processing", datetime.now(UTC), uuid4()
        await session.commit()

    llm = ScriptedLLM({"message": "ответ на другое"}, {"message": "ответ на первое"}, {"message": "ответ на второе"})
    # A later event of the same dialog waits for the earlier one to finish.
    assert not await agents.process_next_event(world.sessions, llm)
    assert llm.calls == []
    # Other dialogs are not blocked by it.
    assert await message(world, world.chat_b, "из другого чата", user=world.user_b)
    assert await agents.process_next_event(world.sessions, llm)
    assert llm.envelope(0)["wake"]["text"] == "из другого чата"

    async with world.sessions.begin() as session:
        await session.execute(update(AgentEvent).where(AgentEvent.status == "processing").values(
            status="pending", lock_token=None, locked_at=None))
    assert await agents.process_next_event(world.sessions, llm)
    assert await agents.process_next_event(world.sessions, llm)
    assert not await agents.process_next_event(world.sessions, llm)
    # Registration order is preserved and the second pass sees the first exchange in the history.
    assert [llm.envelope(i)["wake"]["text"] for i in (1, 2)] == ["первое", "второе"]
    assert llm.transcript(2) == [("user", "первое"), ("assistant", "ответ на первое")]
    async with world.sessions() as session:
        passes = await fetch(session, AgentPass)
        assert [p.event_id for p in passes] == [3, 1, 2]


async def test_stale_timer_is_skipped_when_the_schedule_changes(world):
    wake_at = in_an_hour()
    llm = ScriptedLLM({"next_wake_at": wake_at}, {"next_wake_at": None})
    assert await message(world, world.chat_a, "напомни через час")
    await process(world, llm, world.botx)
    async with world.sessions() as session:
        timer = await one(session, AgentEvent, AgentEvent.kind == "timer")
        conversation = await session.get(AgentConversation, timer.conversation_id)
        assert timer.payload["schedule_version"] == 1 == conversation.schedule_version
        assert aware(conversation.next_wake_at) == datetime.fromisoformat(wake_at)
        assert conversation.initiator_huid == world.user_a

    # A new message before the timer replaces the schedule: the old timer is now stale.
    assert await message(world, world.chat_a, "отмени напоминание")
    await process(world, llm, world.botx)
    await fire_timers(world)
    assert await agents.process_next_event(world.sessions, llm)
    assert len(llm.calls) == 2, "a stale timer must not reach the model"
    async with world.sessions() as session:
        timer = await session.get(AgentEvent, timer.id)
        conversation = await session.get(AgentConversation, timer.conversation_id)
        assert timer.status == "skipped" and timer.processed_at is not None
        assert conversation.next_wake_at is None and conversation.schedule_version == 2
        assert len(await fetch(session, AgentPass)) == 2  # no pass for the skipped timer


async def test_a2a_result_callback_is_idempotent_and_rejects_conflicts(world):
    llm = ScriptedLLM({"message": "Спрошу.", "task": {"text": "задача"}}, {"message": "Готово."})
    await message(world, world.chat_a, "сделай")
    await process(world, llm, world.botx)
    async with world.sessions() as session:
        task = await one(session, AgentTask)
    token = await issue_token(world, world.system_id, "a2a_results")
    notification_token = await issue_token(world, world.system_id, "notification")
    async with world.sessions.begin() as session:
        other = NotificationIntegration(name="Другая система", description="")
        session.add(other)
        await session.flush()
        other_system_id = other.id
    foreign_token = await issue_token(world, other_system_id, "a2a_results")

    result = {
        "event_id": "evt-1", "task_id": task.task_id, "conversation_id": task.conversation_id,
        "status": "succeeded", "result": {"text": "Готово."},
    }
    async with admin_client() as admin:
        async def callback(body, token=token, connector="clouds:express", use_bearer=True):
            headers = {} if connector is None else {"X-Assignment-Connector": connector}
            headers["Authorization" if use_bearer else "X-API-Key"] = f"Bearer {token}" if use_bearer else token
            return await admin.post("/api/v1/a2a/results", json=body, headers=headers)

        # Auth: an a2a_results token of the task's external system; the connector header must match.
        assert (await admin.post("/api/v1/a2a/results", json=result)).status_code == 401
        assert (await callback(result, token=notification_token)).status_code == 401
        assert (await callback(result, token=foreign_token)).status_code == 404
        assert (await callback(result, connector="clouds:other")).status_code == 401
        # Structure: unknown fields, a success without text and a failure without error are refused.
        assert (await callback(result | {"extra": 1})).status_code == 422
        assert (await callback(result | {"result": {"text": "  "}})).status_code == 422
        assert (await callback({k: v for k, v in result.items() if k != "result"})).status_code == 422
        assert (await callback(result | {"status": "failed"})).status_code == 422
        # Unknown task and a conversation that does not match the task.
        assert (await callback(result | {"task_id": "task-unknown"})).status_code == 404
        mismatch = await callback(result | {"conversation_id": "someone:else"})
        assert mismatch.status_code == 409 and mismatch.json()["detail"]["code"] == "conversation_mismatch"
        # First delivery, then exact repeats (either header scheme, without the connector header).
        assert (await callback(result)).status_code == 204
        assert (await callback(result, use_bearer=False)).status_code == 204
        assert (await callback(result, connector=None)).status_code == 204
        # Conflicting outcomes for the same task are refused: one terminal outcome per task.
        conflict = await callback(result | {"result": {"text": "другой текст"}})
        assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "event_conflict"
        closed = await callback(result | {"event_id": "evt-2"})
        assert closed.status_code == 409 and closed.json()["detail"]["code"] == "task_closed"
        journal_url = f"/api/v1/admin/agents/{world.agent_id}/journal"
        journal = (await admin.get(journal_url)).raise_for_status().json()
        pending_event = journal["entries"][0]["event"]
        assert (pending_event["kind"], pending_event["status"], pending_event["result_status"]) == (
            "result", "pending", "succeeded",
        )
    async with world.sessions() as session:
        stored_result = await one(session, AgentResult)
        assert stored_result.event_id == "evt-1" and stored_result.integration_id == world.system_id
        assert stored_result.raw == result | {"error": None}  # the exact body, as received
        assert stored_result.payload == {"result": {"text": "Готово."}}
        result_events = await fetch(session, AgentEvent, AgentEvent.kind == "result")
        assert len(result_events) == 1 and result_events[0].status == "pending"
        assert result_events[0].source_key == f"result:{task.task_id}:evt-1"
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "succeeded" and stored.finished_at is not None
    await process(world, llm, world.botx)
    assert len(llm.calls) == 2 and world.botx.sent[-1].body == "Готово."
    async with admin_client() as admin:
        journal = (await admin.get(journal_url)).raise_for_status().json()
        processed_event = journal["entries"][0]["event"]
        assert (processed_event["status"], processed_event["result_status"]) == ("done", "succeeded")


async def test_a2a_poll_retries_then_wakes_agent_once(world):
    incoming = uuid4()
    llm = ScriptedLLM({"task": {"text": "посчитай"}}, {"message": "Получили 42."})
    await message(world, world.chat_a, "посчитай", message_id=incoming)
    await process(world, llm, world.botx)
    async with world.sessions() as session:
        task = await one(session, AgentTask)
        assert task.status == "submitted"

    outcome = {
        "task_id": task.task_id, "conversation_id": task.conversation_id,
        "event_id": "result-1", "status": "succeeded", "result": {"text": "42"},
    }
    world.portal.poll_responses = [
        httpx.Response(503),
        httpx.Response(200, json={"task_id": task.task_id, "conversation_id": task.conversation_id,
                                 "status": "waiting_timer"}),
        httpx.Response(200, json=outcome),
    ]
    for pending_attempt in (1, 0):
        await make_actions_due(world)
        assert await agents.deliver_next_action(world.sessions, world.botx)
        assert not await agents.deliver_next_action(world.sessions, world.botx)
        async with world.sessions() as session:
            poll = await one(session, AgentAction, AgentAction.kind == "poll_task")
            assert (poll.status, poll.attempts) == ("pending", pending_attempt)
            assert not await fetch(session, AgentEvent, AgentEvent.kind == "result")

    await make_actions_due(world)
    await deliver_all(world, world.botx)
    await process(world, llm, world.botx)
    await make_actions_due(world)
    assert not await agents.deliver_next_action(world.sessions, world.botx)
    assert world.portal.polls == [task.task_id] * 3 and len(world.portal.requests) == 1
    assert [reply.body for reply in world.botx.sent] == ["Получили 42."]
    assert world.botx.sent[0].sync_id == incoming
    async with world.sessions() as session:
        assert (await one(session, AgentResult)).event_id == "result-1"
        assert (await one(session, AgentTask)).status == "succeeded"


async def enable_confirmations(world):
    world.portal.supports_confirmation = True
    async with world.sessions.begin() as session:
        system = await session.get(NotificationIntegration, world.system_id)
        system.a2a_confirmation_enabled = True


def waiting_confirmation(task, pause_id, *, question="Выполнить операцию?", expires_at=None, **identity):
    return httpx.Response(200, json={
        "task_id": task.task_id, "conversation_id": task.conversation_id, "status": "waiting_confirmation",
        "confirmation": {"pause_id": str(pause_id), "question": question, "expires_at": expires_at or in_an_hour()},
        **identity,
    })


async def confirmation_reply(
    world, question_id, *, value="да", sender=None, chat_id=None, event_id=None, author=None,
):
    return await dispatch.dispatch_queued_message(world.internal, world.bot_id, chat_id or world.chat_a, {
        "kind": "message", "sender_id": sender or world.user_a, "message_id": str(event_id or uuid4()),
        "text": value, "is_reply_to_bot": True,
        "reply": {"author_id": str(author or world.bot_id), "message_id": str(question_id)},
    })


async def poll_confirmation(world, task, pause_id, **kwargs):
    world.portal.poll_responses.append(waiting_confirmation(task, pause_id, **kwargs))
    await make_actions_due(world)
    await deliver_all(world, world.botx)


def waiting_input(task, pause_id):
    return httpx.Response(200, json={
        "task_id": task.task_id, "conversation_id": task.conversation_id, "status": "waiting_input",
        "input": {"pause_id": str(pause_id), "question": "Какой путь использовать?", "expires_at": in_an_hour()},
    })


@pytest.mark.parametrize("direct", [False, True])
async def test_a2a_input_resumes_same_task_then_waits_for_separate_confirmation(world, direct):
    await enable_confirmations(world)
    world.portal.supports_input = True
    path = "/api/v1/admin/notification-integrations"
    async with admin_client() as client:
        before = (await client.get(path)).json()[0]
        assert before["a2a_input_enabled"] is False
        response = await client.put(f"{path}/{world.system_id}", json={
            "name": "Почемучка", "description": "Планер", "a2a_input_enabled": True,
        })
        assert response.is_success, response.text
        assert (await client.get(path)).json()[0]["a2a_input_enabled"] is True
    async with world.sessions.begin() as session:
        internal = await session.get(InternalBot, world.internal.id)
        internal.template_id = world.internal.template_id = "example"
        target_id = None
        if direct:
            system = await session.get(NotificationIntegration, world.system_id)
            system.protocol = "a2a"
            target = ExternalA2AAgent(
                integration_id=world.system_id, name="Аналитика", slug="analytics", description="Анализ",
            )
            session.add(target)
            await session.flush()
            target_id = target.id
            agent = await session.get(Agent, world.agent_id)
            agent.a2a_targets_configured = True
            agent.external_system_id = internal.external_system_id = None
            session.add(AgentA2ATarget(agent_id=agent.id, target_id=target_id))

    if direct:
        llm = ScriptedLLM({"message": "Спрошу.", "task": {"text": "задача", "target": target_id}})
        await message(world, world.chat_a, "сделай")
        await process(world, llm)
        async with world.sessions() as session:
            task = await one(session, AgentTask)
    else:
        llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    [submitted] = world.portal.requests
    assert submitted["allow_confirmation"] is submitted["allow_input"] is True
    assert submitted.get("agent") == ("analytics" if direct else None)
    pause_id = uuid4()
    for _ in range(2):
        world.portal.poll_responses.append(waiting_input(task, pause_id))
        await make_actions_due(world)
        await deliver_all(world, world.botx)
    question = world.botx.sent[-1]
    assert len(world.botx.sent) == 2 and question.bubbles is None
    assert question.body.endswith("Ответьте текстом на это сообщение.")
    assert "только автор" in await confirmation_reply(world, question.message_id, sender=world.user_b)
    assert "Отправьте текст" in await confirmation_reply(world, question.message_id, value="   ")
    assert "Сократите" in await confirmation_reply(world, question.message_id, value="а" * 4001)
    await confirmation_reply(world, question.message_id, chat_id=world.chat_b)
    async with world.sessions() as session:
        assert not await fetch(session, AgentAction, AgentAction.kind == "confirm_response")

    event_id = uuid4()
    assert await confirmation_reply(world, question.message_id, event_id=event_id, value="  да  ") == ""
    assert await confirmation_reply(world, question.message_id, value="другой ответ") == ""
    async with world.sessions.begin() as session:
        pause = await session.get(AgentConfirmation, (task.task_id, pause_id),
                                  options=[undefer(AgentConfirmation.decision_text)])
        assert pause.decision_event_id == event_id and pause.decision_text == "да" and pause.decision_value is None
        system = await session.get(NotificationIntegration, world.system_id)
        system.outbound_token = "rotated-token"

    world.portal.response_outcomes = [httpx.ReadTimeout("lost HTTP 202"), httpx.Response(429)]
    for _ in range(3):
        world.portal.poll_responses.append(waiting_input(task, pause_id))
        await make_actions_due(world)
        await deliver_all(world, world.botx)
    assert world.portal.response_requests == [{
        "task_id": task.task_id, "event_id": str(event_id), "pause_id": str(pause_id), "value": "да",
    }] * 3
    assert len(world.portal.decisions) == 1
    [edit] = world.botx.edits
    assert edit.sync_id == question.message_id and edit.body.endswith("Ответ на уточнение отправлен.")
    async with world.sessions() as session:
        pause = await session.get(AgentConfirmation, (task.task_id, pause_id),
                                  options=[undefer(AgentConfirmation.decision_text)])
        assert pause.decision_text is None and pause.decision_finished_at is not None

    boolean_pause_id = uuid4()
    await poll_confirmation(world, task, boolean_pause_id)
    new_question = world.botx.sent[-1]
    assert new_question.message_id != question.message_id and new_question.bubbles is not None
    assert "уточнение уже закрыто" in await confirmation_reply(world, question.message_id, value="путь")
    if direct:
        assert await confirmation_reply(world, new_question.message_id, value="да") == ""
        await deliver_all(world, world.botx)
        assert world.portal.response_requests[-1]["value"] is True
        assert world.portal.response_requests[-1]["pause_id"] == str(boolean_pause_id)
    assert len(world.portal.requests) == len(llm.calls) == 1


@pytest.mark.parametrize("code", ["input_required", "input_expired"])
async def test_a2a_input_terminal_reason_is_shown_without_resubmission(world, code):
    if code == "input_expired":
        world.portal.supports_input = True
        async with world.sessions.begin() as session:
            system = await session.get(NotificationIntegration, world.system_id)
            system.a2a_input_enabled = True
    llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    assert "allow_confirmation" not in world.portal.requests[0]
    if code == "input_expired":
        assert world.portal.requests[0]["allow_input"] is True
        pause_id = uuid4()
        world.portal.poll_responses.append(waiting_input(task, pause_id))
        await make_actions_due(world)
        await deliver_all(world, world.botx)
        question = world.botx.sent[-1]
        async with world.sessions.begin() as session:
            pause = await session.get(AgentConfirmation, (task.task_id, pause_id))
            pause.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        assert "уточнение уже закрыто" in await confirmation_reply(world, question.message_id)
    else:
        assert "allow_input" not in world.portal.requests[0]
    world.portal.poll_responses.append(httpx.Response(200, json={
        "task_id": task.task_id, "conversation_id": task.conversation_id, "event_id": "input-terminal",
        "status": "failed", "error": {"code": code, "message": "Input unavailable"},
    }))
    await make_actions_due(world)
    await deliver_all(world, world.botx)
    await process(world, llm, world.botx)
    assert "уточнен" in world.botx.sent[-1].body.casefold()
    assert not world.portal.response_requests
    assert len(world.portal.requests) == len(llm.calls) == 1
    if code == "input_expired":
        [edit] = world.botx.edits
        assert edit.sync_id == question.message_id
        assert edit.body.endswith("Срок ответа на уточнение истёк.")


async def test_example_native_menu_and_buttons_reach_botx(world, monkeypatch):
    async with world.sessions.begin() as session:
        account = await session.get(Bot, world.bot_id)
        internal = await session.get(InternalBot, world.internal.id)
        internal.template_id = "example"
        internal.groups_enabled = True
        session.add(UserGrant(internal_bot_id=internal.id, user_id=world.user_a, permission="use"))
    monkeypatch.setattr(account_provider, "_accounts", {})
    account_provider.upsert(bot_account(account))
    proof = build_botx_jwt_v2(bot_id=account.id, bot_host="cts.test", secret_key=account.secret_key)
    params = {"bot_id": str(account.id), "user_huid": world.user_a, "chat_type": "chat"}
    async with admin_client() as client:
        headers = {"Authorization": f"Bearer {proof}"}
        response = await client.get("/status", params=params, headers=headers)
        assert response.is_success, response.text
        commands = {entry["body"]: entry["description"] for entry in response.json()["result"]["commands"]}
        assert commands["/help"] == "Показать команды шаблона"
        assert commands["/hello"] == "Поздороваться с пользователем"
        assert "/a2a-confirm" not in commands and "/summary" not in commands
        group = await client.get("/status", params={**params, "chat_type": "group_chat"}, headers=headers)
        assert "/summary" in {entry["body"] for entry in group.json()["result"]["commands"]}
        for chat_type in ("chat", "group_chat"):
            denied = await client.get("/status", params={
                **params, "user_huid": world.user_b, "chat_type": chat_type,
            }, headers=headers)
            assert denied.json()["result"]["commands"] == []

    execution = jobs.JobExecution(0, world.bot_id, world.chat_a, {
        "kind": "message", "text": "/help", "command": "/help",
        "sender_id": world.user_a, "message_id": str(uuid4()),
    }, 1)
    async with world.sessions() as session:
        await jobs._run_template_message(execution, session, world.botx, world.sessions)
        await jobs._deliver(execution, session, world.botx)
    [sent] = world.botx.sent
    assert "`/hello` — Поздороваться с пользователем" in sent.body
    [row] = sent.bubbles
    assert [(button.label, button.command) for button in row] == [
        ("Поздороваться", "/hello"), ("Тип чата", "/chat"),
    ]


async def test_a2a_confirmation_button_validates_native_source_and_removes_buttons(world, monkeypatch):
    await enable_confirmations(world)
    async with world.sessions.begin() as session:
        internal = await session.get(InternalBot, world.internal.id)
        internal.groups_enabled = True
        session.add(UserGrant(internal_bot_id=internal.id, user_id=world.user_a, permission="use"))
    llm = ScriptedLLM({"task": {"text": "Создай задачу"}})
    await agents.record_message_event(
        world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
        chat_id=world.chat_a, chat_type="group", user_id=world.user_a, message_id=str(uuid4()), text="сделай",
    )
    await process(world, llm, world.botx)
    async with world.sessions() as session:
        task = await one(session, AgentTask)
    pause_id = uuid4()
    await poll_confirmation(world, task, pause_id)
    [question] = world.botx.sent
    [row] = question.bubbles
    assert [button.label for button in row] == ["Подтвердить", "Отклонить"]
    accept, decline = row
    assert accept.data == {"pause_id": str(pause_id), "value": True}

    async def click(button, *, source_id=question.message_id, author=world.user_a, data=None):
        event_id = uuid4()
        raw = {
            "bot_id": str(world.bot_id), "sync_id": str(event_id), "proto_version": 4,
            "source_sync_id": str(source_id) if source_id else None,
            "command": {"body": button.command, "command_type": "user",
                        "data": button.data if data is None else data, "metadata": {}},
            "from": {"host": "cts.test", "user_huid": author, "group_chat_id": str(world.chat_a),
                     "chat_type": "group_chat"},
            "entities": [], "attachments": [],
        }
        await incoming_message(BotAPIIncomingMessage.model_validate(raw).to_domain(raw), None)
        execution = await jobs._claim(world.sessions)
        if execution is None:
            return event_id, None
        async with world.sessions() as session:
            await jobs._run_template_message(execution, session, world.botx, world.sessions)
        return event_id, execution.output

    assert (await click(accept, author=world.user_b))[1] is None
    async with world.sessions.begin() as session:
        session.add(UserGrant(internal_bot_id=world.internal.id, user_id=world.user_b, permission="use"))
    assert "только автор" in (await click(accept, author=world.user_b))[1]
    assert "закрыто" in (await click(accept, source_id=uuid4()))[1]
    assert "закрыто" in (await click(accept, data={"pause_id": str(uuid4()), "value": True}))[1]
    assert "Используйте кнопку" in (await click(accept, source_id=None))[1]
    assert "Используйте кнопку" in (await click(accept, data={"pause_id": str(pause_id), "value": "true"}))[1]
    async with world.sessions() as session:
        assert not await fetch(session, AgentAction, AgentAction.kind == "confirm_response")

    edit_message = world.botx.edit_message
    attempted_edits = []

    async def retry_edit(**kwargs):
        attempted_edits.append(kwargs)
        if len(attempted_edits) == 1:
            raise httpx.ReadTimeout("BotX edit acknowledgement lost")
        await edit_message(**kwargs)

    monkeypatch.setattr(world.botx, "edit_message", retry_edit)
    event_id, reply = await click(decline)
    assert reply == ""
    await deliver_all(world, world.botx)
    assert not world.botx.edits
    await make_actions_due(world)
    await deliver_all(world, world.botx)
    assert world.portal.response_requests == [{
        "task_id": task.task_id, "pause_id": str(pause_id), "event_id": str(event_id), "value": False,
    }]
    [edit] = world.botx.edits
    assert edit.sync_id == question.message_id and edit.bubbles == []
    assert len(attempted_edits) == 2 and attempted_edits[0] == attempted_edits[1]
    assert edit.body.endswith("Операция отклонена.")
    assert "Ответьте" not in edit.body
    assert "закрыто" in (await click(accept))[1]
    assert len(world.portal.response_requests) == 1


async def test_a2a_confirmation_repeated_poll_restart_and_explicit_reply(world):
    await enable_confirmations(world)
    llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    assert world.portal.requests[0]["allow_confirmation"] is True
    pause_id = uuid4()
    world.portal.poll_responses.append(waiting_confirmation(task, pause_id))
    await make_actions_due(world)
    assert await agents.deliver_next_action(world.sessions, world.botx)
    async with world.sessions.begin() as session:
        action = await one(session, AgentAction, AgentAction.kind == "confirm_question")
        action.status, action.lock_token = "processing", uuid4()
        action.locked_at = datetime.now(UTC) - timedelta(days=1)
    await agents.release_stale_locks(world.sessions)
    await deliver_all(world, world.botx)
    question = world.botx.sent[-1]
    assert question.body == "Выполнить операцию?\n\nОтветьте «да» или «нет» на это сообщение."
    await agents.release_stale_locks(world.sessions)
    await poll_confirmation(world, task, pause_id)
    assert world.botx.sent.count(question) == 1 and len(world.botx.sent) == 2

    assert "только автор" in await confirmation_reply(world, question.message_id, sender=world.user_b)
    assert "Ответьте" in await confirmation_reply(world, question.message_id, value="да, наверное")
    await confirmation_reply(world, question.message_id, chat_id=world.chat_b)
    await confirmation_reply(world, question.message_id, author=uuid4())
    await dispatch.dispatch_queued_message(world.internal, world.bot_id, world.chat_a, {
        "kind": "message", "sender_id": world.user_a, "message_id": str(uuid4()), "text": "да",
    })
    async with world.sessions() as session:
        assert not await fetch(session, AgentAction, AgentAction.kind == "confirm_response")

    # Competing replies consume a single decision before any network request.
    event_ids = [uuid4(), uuid4()]
    assert await asyncio.gather(*(
        confirmation_reply(world, question.message_id, value=value, event_id=event_id)
        for value, event_id in zip(("да", "нет"), event_ids, strict=True)
    )) == ["", ""]
    async with world.sessions.begin() as session:
        pause = await one(session, AgentConfirmation)
        assert pause.question_message_id == question.message_id
        assert pause.decision_event_id in event_ids
        selected = pause.decision_event_id
        assert pause.decision_value == (selected == event_ids[0])
        system = await session.get(NotificationIntegration, world.system_id)
        system.outbound_token = "rotated-token"
    assert await confirmation_reply(world, question.message_id, event_id=selected) == ""
    assert not world.portal.response_requests
    world.portal.response_outcomes = [
        httpx.ReadTimeout("lost HTTP 202"), httpx.Response(429), httpx.Response(503),
    ]
    for _ in range(4):
        await make_actions_due(world)
        await deliver_all(world, world.botx)
    assert world.portal.response_requests == [{
        "task_id": task.task_id, "event_id": str(selected), "pause_id": str(pause_id),
        "value": selected == event_ids[0],
    }] * 4
    assert len(world.portal.decisions) == 1
    assert len(world.portal.requests) == 1
    assert len(llm.calls) == 1


async def test_a2a_confirmation_new_pause_replaces_old_and_terminal_callback_deduplicates(world):
    await enable_confirmations(world)
    llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    first, second = uuid4(), uuid4()
    await poll_confirmation(world, task, first)
    old_question = world.botx.sent[-1]
    await confirmation_reply(world, old_question.message_id)
    await deliver_all(world, world.botx)
    await poll_confirmation(world, task, second, question="Выполнить операцию с новыми параметрами?")
    new_question = world.botx.sent[-1]
    assert new_question.message_id != old_question.message_id
    assert "закрыто" in await confirmation_reply(world, old_question.message_id)
    await confirmation_reply(world, new_question.message_id, value="нет")
    world.portal.response_outcomes.append(httpx.ReadTimeout("Portal записал отказ, ответ потерялся"))
    await deliver_all(world, world.botx)
    assert [body["value"] for body in world.portal.response_requests] == [True, False]

    outcome = {
        "task_id": task.task_id, "conversation_id": task.conversation_id,
        "event_id": "confirmation-result", "status": "failed",
        "error": {"code": "confirmation_declined", "message": "Declined"},
    }
    world.portal.poll_responses.append(httpx.Response(200, json=outcome))
    await make_actions_due(world)
    await deliver_all(world, world.botx)
    assert world.portal.response_requests[1] == world.portal.response_requests[2]
    callback_token = await issue_token(world, world.system_id, "a2a_results")
    async with admin_client() as client:
        headers = {"Authorization": f"Bearer {callback_token}", "X-Assignment-Connector": world.portal.connector}
        nonterminal = {
            "task_id": task.task_id, "conversation_id": task.conversation_id,
            "event_id": "not-a-result", "status": "waiting_confirmation",
        }
        assert (await client.post("/api/v1/a2a/results", json=nonterminal, headers=headers)).status_code == 422
        response = await client.post("/api/v1/a2a/results", json=outcome, headers={
            "Authorization": f"Bearer {callback_token}", "X-Assignment-Connector": world.portal.connector,
        })
        assert response.is_success, response.text
    await process(world, llm, world.botx)
    assert "отклонена" in world.botx.sent[-1].body
    assert "закрыто" in await confirmation_reply(world, new_question.message_id)
    assert len(world.portal.requests) == 1
    assert len(llm.calls) == 1
    async with world.sessions() as session:
        assert (await one(session, AgentResult)).event_id == outcome["event_id"]
        assert len(await fetch(session, AgentEvent, AgentEvent.kind == "result")) == 1
        assert all(pause.closed_at for pause in await fetch(session, AgentConfirmation))
        stored = await session.scalar(select(AgentTask).options(undefer(AgentTask.confirmation_bearer)))
        assert stored.confirmation_bearer is None


@pytest.mark.parametrize("http_status", [409, 422])
async def test_a2a_confirmation_response_conflict_and_format_error(world, http_status):
    await enable_confirmations(world)
    _, task = await delegate(world)
    await deliver_all(world, world.botx)
    pause_id = uuid4()
    await poll_confirmation(world, task, pause_id)
    question = world.botx.sent[-1]
    await confirmation_reply(world, question.message_id)
    world.portal.response_outcomes.append(httpx.Response(http_status, headers={
        "Content-Type": "application/problem+json",
    }, json={"code": "confirmation_conflict" if http_status == 409 else "validation_error"}))
    polls = len(world.portal.polls)
    await deliver_all(world, world.botx)
    assert "закрыто" in await confirmation_reply(world, question.message_id)
    if http_status == 409:
        assert len(world.portal.polls) == polls + 1
        assert world.botx.sent[-1] == question
    else:
        assert "формат ответа" in world.botx.sent[-1].body
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "confirm_response")
        assert action.status == "failed"
        assert action.last_error.startswith("confirmation_conflict" if http_status == 409 else "validation_error")
    assert len(world.portal.response_requests) == 1 and len(world.portal.requests) == 1


@pytest.mark.parametrize("expired", [False, True])
async def test_a2a_confirmation_does_not_accept_expired_or_replay_uncertain_question(world, expired):
    await enable_confirmations(world)
    llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    pause_id = uuid4()
    await poll_confirmation(world, task, pause_id)
    question = world.botx.sent[-1]
    async with world.sessions.begin() as session:
        if expired:
            pause = await session.get(AgentConfirmation, (task.task_id, pause_id))
            pause.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        else:
            action = await one(session, AgentAction, AgentAction.kind == "confirm_question")
            # The worker died after BotX received the question and before the acknowledgement committed.
            action.status, action.lock_token = "processing", uuid4()
            action.locked_at = datetime.now(UTC) - timedelta(days=1)
            action.delivered_message_id = None
            pause = await session.get(AgentConfirmation, (task.task_id, pause_id))
            pause.question_message_id = None
    await agents.release_stale_locks(world.sessions)
    await poll_confirmation(world, task, pause_id)
    assert len(world.botx.sent) == 2
    if expired:
        assert "закрыто" in await confirmation_reply(world, question.message_id)
    world.portal.poll_responses.append(httpx.Response(200, json={
        "task_id": task.task_id, "conversation_id": task.conversation_id, "event_id": "expiry",
        "status": "failed", "error": {"code": "confirmation_expired", "message": "Expired"},
    }))
    await make_actions_due(world)
    await deliver_all(world, world.botx)
    await process(world, llm, world.botx)
    assert "срок подтверждения" in world.botx.sent[-1].body
    assert not world.portal.response_requests and len(world.portal.requests) == 1
    if expired:
        [edit] = world.botx.edits
        assert edit.sync_id == question.message_id and not edit.bubbles
        assert edit.body.endswith("Срок подтверждения истёк.")


async def test_a2a_confirmation_setting_is_saved_at_submission_and_reused_after_retry(world):
    base = "/api/v1/admin/notification-integrations"
    url = f"{base}/{world.system_id}"
    system = {"name": "Почемучка", "description": "Планер", "slug": "portal", "protocol": "a2a"}
    _, task = await delegate(world)
    async with admin_client() as client:
        before = (await client.get(base)).json()[0]
        assert before["a2a_confirmation_enabled"] is False
        assert (await client.put(url, json={**system, "a2a_confirmation_enabled": True})).is_success
        assert (await client.put(url, json=system)).is_success
        assert (await client.get(base)).json()[0]["a2a_confirmation_enabled"] is True
        world.portal.supports_confirmation = True
        world.portal.scripted.append(httpx.Response(503))
        await deliver_all(world, world.botx)
        assert (await client.put(url, json={**system, "a2a_confirmation_enabled": False})).is_success
    await make_actions_due(world)
    await deliver_all(world, world.botx)
    assert [request["task_id"] for request in world.portal.requests] == [task.task_id] * 2
    assert [request["allow_confirmation"] for request in world.portal.requests] == [True] * 2


@pytest.mark.parametrize("launch", ["timer", "test_chat"])
async def test_a2a_confirmation_is_omitted_for_noninteractive_launches(world, launch):
    await enable_confirmations(world)
    async with world.sessions.begin() as session:
        system = await session.get(NotificationIntegration, world.system_id)
        system.a2a_input_enabled = True
    world.portal.supports_confirmation = False
    if launch == "timer":
        llm = ScriptedLLM({"next_wake_at": in_an_hour()}, {"task": {"text": "По расписанию"}})
        await message(world, world.chat_a, "запланируй")
        await process(world, llm)
        await fire_timers(world)
    else:
        llm = ScriptedLLM({"task": {"text": "Из тестового чата"}})
        await agents.record_message_event(
            world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
            chat_id=world.chat_a, chat_type="personal", user_id=world.user_a, message_id=str(uuid4()),
            text="сделай", test_chat=True,
        )
    await process(world, llm, world.botx)
    assert "allow_confirmation" not in world.portal.requests[0]
    assert "allow_input" not in world.portal.requests[0]
    async with world.sessions() as session:
        assert (await one(session, AgentTask)).status == "submitted"


async def test_a2a_confirmation_unsupported_target_problem_is_shown_without_resubmission(world):
    await enable_confirmations(world)
    llm, _ = await delegate(world)
    world.portal.scripted.append(httpx.Response(
        422, headers={"Content-Type": "application/problem+json"},
        json={"code": "confirmation_unsupported_for_target", "detail": "Unsupported"},
    ))
    await deliver_all(world, world.botx)
    await process(world, llm, world.botx)
    assert "только для поручений планера" in world.botx.sent[-1].body
    assert len(world.portal.requests) == len(llm.calls) == 1
    async with world.sessions() as session:
        assert (await one(session, AgentTask)).result["error"]["code"] == "confirmation_unsupported_for_target"


@pytest.mark.parametrize("identity_field", ["task_id", "conversation_id"])
async def test_a2a_confirmation_poll_rejects_mismatched_identity(world, identity_field):
    await enable_confirmations(world)
    _, task = await delegate(world)
    await deliver_all(world, world.botx)
    await poll_confirmation(world, task, uuid4(), **{identity_field: "foreign-id"})
    assert len(world.botx.sent) == 1
    async with world.sessions() as session:
        assert not await fetch(session, AgentConfirmation)
        assert (await one(session, AgentTask)).result["error"]["code"] == "a2a_poll_mismatch"


@pytest.mark.parametrize("legacy_endpoint", [False, True])
async def test_a2a_poll_can_be_retried_without_resubmitting(world, legacy_endpoint):
    llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    if legacy_endpoint:
        # Simulate a task whose POST was sent to an old endpoint before the fix.
        path = "/api/v1/integrations/assignments"
        world.portal.routes = {path: "portal-token"}
        async with world.sessions.begin() as session:
            system = await session.get(NotificationIntegration, world.system_id)
            system.slug, system.protocol, system.outbound_url = "portal", "a2a", "https://portal.test" + path
            poll = await one(session, AgentAction, AgentAction.kind == "poll_task")
            poll.payload = {"endpoint": system.outbound_url}
    world.portal.poll_responses = [httpx.Response(200, json={
        "task_id": "another-task", "conversation_id": task.conversation_id, "status": "running",
    })]
    await make_actions_due(world)
    await deliver_all(world, world.botx)
    async with world.sessions.begin() as session:
        poll = await one(session, AgentAction, AgentAction.kind == "poll_task")
        assert poll.last_error.startswith("a2a_poll_mismatch:")
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "poll_failed"
        await agents.retry_action(session, poll.id)
        assert stored.status == "submitted"
    await deliver_all(world, world.botx)
    assert world.portal.polls == [task.task_id] * 2
    assert len(world.portal.requests) == 1
    assert len(llm.calls) == 1


async def test_a2a_post_200_stops_delivery_with_an_endpoint_error(world):
    world.portal.scripted = [httpx.Response(200, text="<html>Frontend</html>")]
    await delegate(world)
    await deliver_all(world, world.botx)
    await make_actions_due(world)
    assert not await agents.deliver_next_action(world.sessions, world.botx)
    assert len(world.portal.requests) == 1 and world.portal.polls == []
    async with world.sessions() as session:
        task = await one(session, AgentTask)
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert task.status == "delivery_failed"
        assert task.result["error"]["code"] == "a2a_unexpected_submit_status"
        assert "HTTP 202" in action.last_error
        assert not await fetch(session, AgentAction, AgentAction.kind == "poll_task")


@pytest.mark.parametrize(("path", "status_code", "fallback", "action_status"), [
    ("/api/v4/botx/events/reply_event", 404, True, "completed"),
    ("/api/v4/botx/events/reply_event", 404, True, "uncertain"),
    ("/api/v4/botx/events/reply_event", 403, False, "pending"),
    ("/api/v2/botx/bots/token", 404, False, "pending"),
])
async def test_agent_falls_back_to_direct_send_for_missing_reply_endpoint(
    world, monkeypatch, path, status_code, fallback, action_status,
):
    incoming_id = uuid4()
    sent_id = uuid4()
    calls = []
    response = httpx.Response(
        status_code, text="404 page not found",
        request=httpx.Request("POST", f"https://cts.test{path}"),
    )

    async def reply_message(*, bot_id, sync_id, body, metadata):
        calls.append(("reply", bot_id, sync_id, body))
        raise InvalidBotXStatusCodeError(response)

    async def send_message(*, bot_id, chat_id, body):
        calls.append(("send", bot_id, chat_id, body))
        if action_status == "uncertain":
            raise CallbackNotReceivedError(sent_id)
        return sent_id

    monkeypatch.setattr(world.botx, "reply_message", reply_message)
    monkeypatch.setattr(world.botx, "send_message", send_message)
    await message(world, world.chat_a, "Привет", message_id=incoming_id)
    await process(world, ScriptedLLM({"message": "Привет!"}), world.botx)
    expected = [("reply", world.bot_id, incoming_id, "Привет!")]
    if fallback:
        expected.append(("send", world.bot_id, world.chat_a, "Привет!"))
    assert calls == expected
    async with world.sessions() as session:
        action = await one(session, AgentAction)
        assert action.status == action_status and action.attempts == 1
        assert action.delivered_message_id == (
            sent_id if action_status in {"completed", "uncertain"} else None
        )


async def test_restart_between_decision_and_send_delivers_each_action_once(world):
    wake_at = in_an_hour()
    incoming = uuid4()
    llm = ScriptedLLM({"message": "Принял.", "task": {"text": "задача"}, "next_wake_at": wake_at})
    await message(world, world.chat_a, "сделай и напомни", message_id=incoming)
    assert await agents.process_next_event(world.sessions, llm)
    # The worker dies here: the decision is committed, nothing has been sent yet.
    assert world.botx.sent == [] and world.portal.requests == []

    await world.engine.dispose()
    restarted_engine = create_async_engine(f"sqlite+aiosqlite:///{world.db_path}")
    restarted = async_sessionmaker(restarted_engine, expire_on_commit=False)
    try:
        await agents.release_stale_locks(restarted)
        # Scheduled wakes and tasks survive the restart.
        async with restarted() as session:
            actions = await fetch(session, AgentAction)
            assert sorted(a.kind for a in actions) == ["send_message", "submit_task"]
            assert all(a.status == "pending" for a in actions)
            assert len(await fetch(session, AgentEvent, AgentEvent.kind == "timer")) == 1
            assert (await one(session, AgentTask)).status == "pending"
        assert await agents.deliver_next_action(restarted, world.botx)
        assert await agents.deliver_next_action(restarted, world.botx)
        assert not await agents.deliver_next_action(restarted, world.botx)
        assert [(s.sync_id, s.body) for s in world.botx.sent] == [(incoming, "Принял.")]
        assert len(world.portal.requests) == 1
        task_id = world.portal.requests[0]["task_id"]
        async with restarted() as session:
            assert sorted(a.status for a in await fetch(session, AgentAction)) == ["completed", "completed", "pending"]

        # Crash after the portal accepted the task but before the local commit: the stale
        # lock is released and the same task_id is submitted again without duplicating work.
        stale = datetime.now(UTC) - timedelta(hours=1)
        async with restarted.begin() as session:
            await session.execute(update(AgentAction).where(AgentAction.kind != "poll_task").values(
                status="processing", locked_at=stale, lock_token=uuid4(),
            ))
        await agents.release_stale_locks(restarted)
        async with restarted() as session:
            by_kind = {a.kind: a for a in await fetch(session, AgentAction)}
            # BotX cannot deduplicate a send of unknown outcome: it is parked, not repeated.
            assert by_kind["send_message"].status == "uncertain"
            assert by_kind["send_message"].last_error == "worker_lost"
            assert by_kind["submit_task"].status == "pending"
        assert await agents.deliver_next_action(restarted, world.botx)
        assert [r["task_id"] for r in world.portal.requests] == [task_id, task_id]
        assert not await agents.deliver_next_action(restarted, world.botx)
        assert len(world.botx.sent) == 1
        async with restarted.begin() as session:
            action = await one(session, AgentAction, AgentAction.kind == "send_message")
            assert (await agents.retry_action(session, action.id)).status == "pending"
        assert await agents.deliver_next_action(restarted, world.botx)
        assert len(world.botx.sent) == 2  # the operator reconciled the uncertain send first

        # A pass interrupted between the lock and the decision is re-run from the queue.
        await fire_timers(world, restarted)
        async with restarted.begin() as session:
            await session.execute(update(AgentEvent).where(AgentEvent.kind == "timer").values(
                status="processing", locked_at=stale, lock_token=uuid4(),
            ))
        await agents.release_stale_locks(restarted)
        llm.queue.append({"message": "Напоминаю."})
        assert await agents.process_next_event(restarted, llm)
        assert await agents.deliver_next_action(restarted, world.botx)
        assert world.botx.sent[-1].body == "Напоминаю."
    finally:
        await restarted_engine.dispose()


# --------------------------------------------------------------------------------------
# LLM failures: bounded retry, nothing acted upon until the decision is valid
# --------------------------------------------------------------------------------------


async def test_llm_errors_retry_within_bounds_and_fail_before_any_action(world):
    llm = ScriptedLLM(llm_outage(), llm_outage(), {"message": "с третьей попытки"})
    assert await message(world, world.chat_a, "вопрос")
    assert await agents.process_next_event(world.sessions, llm)
    async with world.sessions() as session:
        passed = await one(session, AgentPass)
        assert passed.status == "decision_saved" and passed.attempts == 3 and passed.error is None
    await deliver_all(world, world.botx)
    assert [s.body for s in world.botx.sent] == ["с третьей попытки"]

    # Retryable failures give up after the configured limit and are recorded.
    failing = ScriptedLLM(*[llm_outage() for _ in range(3)])
    assert await message(world, world.chat_a, "ещё вопрос")
    assert await agents.process_next_event(world.sessions, failing)
    assert len(failing.calls) == 3 == main.settings.agent_llm_max_attempts
    # Non-retryable failures stop at the first attempt.
    auth = ScriptedLLM(LLMProviderError(LLMErrorCode.AUTHENTICATION, "LLM authentication failed", False))
    assert await message(world, world.chat_a, "третий вопрос")
    assert await agents.process_next_event(world.sessions, auth)
    assert len(auth.calls) == 1
    async with world.sessions() as session:
        passes = await fetch(session, AgentPass)
        assert [(p.status, p.attempts) for p in passes] == [("decision_saved", 3), ("error", 3), ("error", 1)]
        assert "[llm_upstream]" in passes[1].error and "[llm_authentication]" in passes[2].error
        events = await fetch(session, AgentEvent)
        assert [e.status for e in events] == ["done", "failed", "failed"]
        assert "llm_upstream" in events[1].error and events[1].processed_at is not None
        assert len(await fetch(session, AgentAction)) == 1
    assert not await agents.deliver_next_action(world.sessions, world.botx)


async def test_llm_output_errors_are_retried_like_validation_errors(world):
    # An invalid JSON answer and a bad decision both heal on a repeated call.
    llm = ScriptedLLM(LLMOutputError("модель вернула не-JSON"), {"message": "ок"})
    assert await message(world, world.chat_a, "вопрос")
    assert await agents.process_next_event(world.sessions, llm)
    assert len(llm.calls) == 2
    async with world.sessions() as session:
        passed = await one(session, AgentPass)
        assert passed.status == "decision_saved" and passed.attempts == 2


@pytest.mark.parametrize(
    "decision",
    [
        {"message": "   "},
        {"next_wake_at": "2000-01-01T00:00:00Z"},
        {"message": "ок", "task": {"text": " "}},
        {"message": "ок", "task": {"text": "x" * 20001}},
        {"message": "x" * 4001},
    ],
)
async def test_invalid_decisions_never_reach_the_dialog(world, decision):
    llm = ScriptedLLM(*[decision for _ in range(3)])
    assert await message(world, world.chat_a, "вопрос")
    assert await agents.process_next_event(world.sessions, llm)
    assert len(llm.calls) == 3
    async with world.sessions() as session:
        passed = await one(session, AgentPass)
        event = await one(session, AgentEvent)
        assert passed.status == "error" and "ValidationError" in passed.error
        assert event.status == "failed" and passed.decision is None
        assert not await fetch(session, AgentAction)
        assert not await fetch(session, AgentTask)
        conversation = await one(session, AgentConversation)
        assert conversation.next_wake_at is None and conversation.schedule_version == 0
    assert world.botx.sent == [] and world.portal.requests == []


async def test_pass_pins_the_prompt_revision_it_started_with(world):
    llm = ScriptedLLM({"message": "старый промпт"}, {"message": "новый промпт"})
    assert await message(world, world.chat_a, "один")
    await process(world, llm, world.botx)
    async with admin_client() as admin:
        response = await admin.put(f"/api/v1/admin/agents/{world.agent_id}", json={
            "name": "Помощник", "internal_bot_id": str(world.internal.id),
            "prompt": "Ты — строгий ассистент.", "expected_revision": 1, "author": "Иванов",
        })
        assert response.status_code == 200 and response.json()["prompt_revision"] == 2
    assert await message(world, world.chat_a, "два")
    await process(world, llm, world.botx)
    assert llm.system_prompt(0).startswith("Ты — помощник команды.")
    assert llm.system_prompt(1).startswith("Ты — строгий ассистент.")
    async with world.sessions() as session:
        assert [p.prompt_revision for p in await fetch(session, AgentPass)] == [1, 2]
        revisions = await fetch(session, AgentPromptRevision)
        assert [(r.revision, r.author) for r in revisions] == [(1, "admin"), (2, "Иванов")]
        assert all(r.created_at is not None for r in revisions)
        agent = await session.get(Agent, world.agent_id)
        assert agent.prompt == "Ты — строгий ассистент." and agent.updated_by == "Иванов"


# --------------------------------------------------------------------------------------
# Task submission outcomes
# --------------------------------------------------------------------------------------


async def test_task_submission_retries_transport_failures_with_the_same_key(world):
    world.portal.scripted = [httpx.Response(503, text="unavailable"), httpx.Response(429)]
    _llm, task = await delegate(world)
    assert await agents.deliver_next_action(world.sessions, world.botx)  # the reply
    assert await agents.deliver_next_action(world.sessions, world.botx)  # task: 503 → rescheduled
    assert not await agents.deliver_next_action(world.sessions, world.botx)  # not due yet
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert action.status == "pending" and action.attempts == 1
        assert "HTTPStatusError" in action.last_error and action.next_attempt_at is not None
        assert (await session.get(AgentTask, task.id)).status == "pending"
    await make_actions_due(world)
    assert await agents.deliver_next_action(world.sessions, world.botx)  # task: 429 → rescheduled
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert action.status == "pending" and action.attempts == 2
    await make_actions_due(world)
    assert await agents.deliver_next_action(world.sessions, world.botx)  # task: accepted
    assert [r["task_id"] for r in world.portal.requests] == [task.task_id] * 3
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert action.status == "completed" and action.attempts == 3 and action.last_error is None
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "submitted" and stored.delivered_at is not None


async def store_run_credential(world, chat_id, *, source_slug="external-system", payload=None):
    """Save a run credential as chat meta through the same helper the ingress will use."""
    async with world.sessions.begin() as session:
        chat = await session.scalar(select(Chat).where(
            Chat.bot_id == world.bot_id, Chat.chat_id == chat_id,
        ))
        if chat is None:
            chat = Chat(bot_id=world.bot_id, chat_id=chat_id, chat_type="personal")
            session.add(chat)
            await session.flush()
        await agents.set_chat_run_credential(
            session, bot_id=world.bot_id, chat_id=chat_id,
            source_slug=source_slug, auth_type="bearer",
            payload=payload if payload is not None else {"token": "temporary-external-token"},
        )


async def test_task_submission_encrypts_chat_run_credentials(world):
    await store_run_credential(world, world.chat_a)
    await delegate(world)
    await deliver_all(world, world.botx)

    assert len(world.portal.requests) == 1
    payload = world.portal.requests[0]
    entry = payload["credentials"][0]
    assert entry["source_slug"] == "external-system" and entry["auth_type"] == "bearer"
    # Only the ciphertext blob travels; the token itself never appears in the body.
    assert "temporary-external-token" not in json.dumps(payload)
    blob = base64.b64decode(entry["token"])
    assert blob[0] == 1 and len(blob) == 1 + 12 + 16 + len(b'{"token": "temporary-external-token"}')
    assert world.portal.run_credentials == [{
        "task_id": payload["task_id"],
        "credentials": [{
            "source_slug": "external-system", "auth_type": "bearer",
            "payload": {"token": "temporary-external-token"},
        }],
    }]
    async with world.sessions() as session:
        assert (await one(session, AgentTask)).status == "submitted"


async def test_task_submission_retry_uses_the_refreshed_chat_run_credential(world):
    await store_run_credential(world, world.chat_a, payload={"token": "old-external-token"})
    world.portal.scripted = [httpx.Response(503, text="unavailable")]
    _llm, task = await delegate(world)
    assert await agents.deliver_next_action(world.sessions, world.botx)  # the reply
    assert await agents.deliver_next_action(world.sessions, world.botx)  # task: 503 → rescheduled
    # The external system refreshes the chat token while the task waits for a retry.
    await store_run_credential(world, world.chat_a, payload={"token": "new-external-token"})
    await make_actions_due(world)
    assert await agents.deliver_next_action(world.sessions, world.botx)  # task: accepted with the new blob
    assert [r["task_id"] for r in world.portal.requests] == [task.task_id] * 2
    assert "old-external-token" not in json.dumps(world.portal.requests[-1])
    assert world.portal.run_credentials == [{
        "task_id": task.task_id,
        "credentials": [{
            "source_slug": "external-system", "auth_type": "bearer",
            "payload": {"token": "new-external-token"},
        }],
    }]


async def test_broken_chat_run_credential_rejects_the_task_without_submission(world):
    async with world.sessions.begin() as session:
        session.add(Chat(
            bot_id=world.bot_id, chat_id=world.chat_a, chat_type="personal",
            settings={"a2a_run_credentials": [
                # A stored payload that does not match auth_type=bearer (no token field).
                {"source_slug": "external-system", "auth_type": "bearer", "payload": json.dumps({"no": "token"})},
            ]},
        ))
    _llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    assert not world.portal.requests
    async with world.sessions() as session:
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "delivery_failed" and stored.finished_at is not None
        assert stored.result["error"]["code"] == "run_credential_invalid"


async def test_task_submission_gives_up_after_bounded_attempts_and_wakes_the_agent(world, monkeypatch):
    monkeypatch.setattr(main.settings, "agent_task_max_attempts", 2)
    world.portal.scripted = [httpx.Response(503, text="unavailable"), httpx.Response(503, text="unavailable")]
    llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    await make_actions_due(world)
    await deliver_all(world, world.botx)
    assert len(world.portal.requests) == 2
    async with world.sessions() as session:
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "delivery_failed" and stored.finished_at is not None
        assert stored.result["error"]["code"] == "delivery_failed"
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert action.status == "failed" and action.attempts == 2
        wake = await one(session, AgentEvent, AgentEvent.kind == "result")
        assert wake.payload == {
            "task_id": task.task_id, "status": "failed", "initiator_huid": world.user_a,
            "initiator_name": None, "timezone": None, "identity": None,
            "reply_to_message_id": str(task.reply_to_message_id),
            "error": {"code": "delivery_failed", "message": "Исполнитель A2A не принял поручение после нескольких попыток."},
        }
    # The agent learns about the failure through a result wake, like any other outcome.
    assert await agents.process_next_event(world.sessions, llm)
    assert llm.envelope(1)["wake"]["kind"] == "result" and llm.envelope(1)["wake"]["status"] == "failed"
    assert llm.envelope(1)["wake"]["error"]["code"] == "delivery_failed"
    assert llm.envelope(1)["tasks"][0]["status"] == "delivery_failed"
    await deliver_all(world, world.botx)
    assert world.botx.sent[-1].body == "Понял."


@pytest.mark.parametrize(
    ("response", "code"),
    [
        (httpx.Response(409, json={"detail": {"code": "task_conflict", "message": "конфликт"}}), "task_conflict"),
        (httpx.Response(422, json={"detail": {"code": "validation_error", "message": "невалидно"}}), "validation_error"),
        (httpx.Response(404), "rejected"),
        (httpx.Response(401, json={"detail": "Invalid A2A credentials"}), "rejected"),
        (httpx.Response(503, json={"detail": {"code": "a2a_result_route_unavailable", "message": "нет маршрута"}}),
         "a2a_result_route_unavailable"),
    ],
)
async def test_task_submission_permanent_rejections_are_not_retried(world, response, code, caplog):
    world.portal.scripted = [response]
    _llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    assert len(world.portal.requests) == 1
    assert f"stage=submit http_status={response.status_code} code={code!r}" in caplog.text
    async with world.sessions() as session:
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "delivery_failed"
        assert stored.result["error"]["code"] == code
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert action.status == "failed" and action.attempts == 1
        assert action.last_error.startswith(f"{code}: ")
        wake = await one(session, AgentEvent, AgentEvent.kind == "result")
        assert wake.payload["error"]["code"] == code and wake.payload["status"] == "failed"


async def test_task_submission_with_mismatched_ack_is_retried_not_trusted(world):
    world.portal.scripted = [httpx.Response(202, json={"task_id": "task-other"})]
    _llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert action.status == "pending" and "другой task_id" in action.last_error
        assert (await session.get(AgentTask, task.id)).status == "pending"
        assert not await fetch(session, AgentEvent, AgentEvent.kind == "result")


async def test_task_user_carries_the_initiator_identity(world):
    llm = ScriptedLLM({"message": "Спрошу.", "task": {"text": "задача"}})
    assert await agents.record_message_event(
        world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
        chat_id=world.chat_a, chat_type="personal", user_id=world.user_a, message_id=str(uuid4()),
        text="сделай", sender_name="Иванов Иван Иванович", sender_timezone="Asia/Novosibirsk",
        identity={"ad_login": "ivanovi", "ad_domain": "corp"},
    )
    await process(world, llm)
    await deliver_all(world, world.botx)
    # Everything the gateway knows about the initiator travels inside the task's user field.
    assert [request["user"] for request in world.portal.requests] == [{
        "clouds": world.user_a, "name": "Иванов Иван Иванович",
        "ad_login": "ivanovi", "ad_domain": "corp", "timezone": "Asia/Novosibirsk",
    }]
    async with world.sessions() as session:
        task = await one(session, AgentTask)
        assert task.initiator_name == "Иванов Иван Иванович"
        assert task.initiator_timezone == "Asia/Novosibirsk"


async def test_task_submission_resolves_initiator_mail_when_identity_is_not_linked(world, monkeypatch):
    world.portal.linked.clear()
    cts = FakeCTS()
    created = []

    async def find_user_by_ad(login, domain):
        cts.lookups.append((login, domain))
        return {"user_huid": world.user_a, "email": "alice@corp.test"}

    cts.find_user_by_ad = find_user_by_ad

    def fake_client(**kwargs):
        created.append(kwargs)
        return cts

    monkeypatch.setattr(botx_client, "BotXClient", fake_client)
    _llm, task = await delegate(world, identity={"ad_login": "alice", "ad_domain": "corp"})
    await deliver_all(world, world.botx)
    # The first attempt was refused for a missing mail; the second carried the resolved mail.
    assert [r["user"] for r in world.portal.requests] == [
        {"clouds": world.user_a, "ad_login": "alice", "ad_domain": "corp"},
        {"clouds": world.user_a, "ad_login": "alice", "ad_domain": "corp", "mail": "alice@corp.test"},
    ]
    assert cts.lookups == [("alice", "corp")]
    assert created == [{"bot_id": world.bot_id, "cts_url": "https://cts.test", "secret_key": "cts-secret"}]
    async with world.sessions() as session:
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "submitted" and stored.initiator_mail == "alice@corp.test"
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert action.status == "completed" and action.attempts == 1


async def test_task_submission_without_resolvable_identity_fails_with_the_portal_code(world, monkeypatch):
    world.portal.linked.clear()
    monkeypatch.setattr(botx_client, "BotXClient", FakeCTS)
    _llm, task = await delegate(world, identity={"ad_login": "bob", "ad_domain": "corp"})
    await deliver_all(world, world.botx)
    assert len(world.portal.requests) == 1
    async with world.sessions() as session:
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "delivery_failed"
        assert stored.result["error"]["code"] == "identity_not_linked"


async def test_task_without_portal_connection_fails_visibly(world):
    async with world.sessions.begin() as session:
        (await session.get(NotificationIntegration, world.system_id)).outbound_url = None
    _llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    assert world.portal.requests == []
    async with world.sessions() as session:
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "delivery_failed"
        assert stored.result["error"]["code"] == "portal_not_configured"


async def test_failed_task_submission_can_be_retried_by_the_operator(world):
    world.portal.scripted = [httpx.Response(409, json={"detail": {"code": "task_conflict", "message": "x"}})]
    _llm, task = await delegate(world)
    await deliver_all(world, world.botx)
    async with world.sessions.begin() as session:
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert action.status == "failed"
        await agents.retry_action(session, action.id)
        assert action.status == "pending"
        assert (await session.get(AgentTask, task.id)).status == "pending"
    assert await agents.deliver_next_action(world.sessions, world.botx)
    assert [r["task_id"] for r in world.portal.requests] == [task.task_id] * 2
    async with world.sessions() as session:
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "submitted" and stored.result is None
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert action.status == "completed" and action.attempts == 2


# --------------------------------------------------------------------------------------
# Group dialogs and replies
# --------------------------------------------------------------------------------------


async def test_group_reply_answers_in_thread_and_carries_referenced_context(world):
    question, incoming = uuid4(), uuid4()
    llm = ScriptedLLM({"message": "Проверю.", "task": {"text": "проверь документ"}}, {"message": "Готово."})
    assert await agents.record_message_event(
        world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
        chat_id=world.chat_a, chat_type="group", user_id=world.user_a, message_id=str(incoming),
        text="проверь это", reply={"body": "Содержимое документа", "message_id": str(question)},
    )
    assert await agents.process_next_event(world.sessions, llm)
    assert llm.envelope(0)["wake"] == {
        "kind": "message", "text": "проверь это", "chat_type": "group",
        "message_id": str(incoming), "reply_to": {"text": "Содержимое документа", "message_id": str(question)},
    }
    # Groups get a ready-made mention of the speaker; the model only has to copy it.
    assert llm.envelope(0)["sender"] == {
        "huid": world.user_a, "name": None, "mention": f"<embed_mention>USER:{world.user_a}:</embed_mention>",
    }
    await deliver_all(world, world.botx)
    [sent] = world.botx.sent
    # The reply lands under the user's message; the quoted message travels as context.
    assert sent.method == "reply" and sent.sync_id == incoming and sent.body == "Проверю."
    assert "reply_to" not in world.portal.requests[0]
    assert world.portal.requests[0]["data"]["referenced_context"] == {
        "text": "Содержимое документа", "message_id": str(question),
    }
    async with world.sessions() as session:
        conversation = await one(session, AgentConversation)
        assert conversation.chat_type == "group" and conversation.reply_to_message_id == incoming
        stored = await one(session, AgentTask)
        assert stored.reply_to_message_id == incoming and stored.initiator_huid == world.user_a

    # In groups every incoming line is prefixed with the sender so parallel speakers stay apart.
    assert await agents.record_message_event(
        world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
        chat_id=world.chat_a, chat_type="group", user_id=world.user_b, message_id=str(uuid4()), text="ну что?",
    )
    assert await agents.process_next_event(world.sessions, llm)
    assert llm.transcript(1)[:2] == [
        ("user", f"[{world.user_a[:8]}] проверь это"), ("assistant", "Проверю."),
    ]
    assert llm.envelope(1)["sender"]["huid"] == world.user_b


# --------------------------------------------------------------------------------------
# Admin API: prompt with revision check, journal, retries, re-binding
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("own_endpoint", [False, True])
async def test_agent_routes_to_one_of_its_configured_external_agents(world, own_endpoint):
    world.portal.supports_confirmation = world.portal.supports_input = True
    systems = "/api/v1/admin/notification-integrations"
    system_url = f"{systems}/{world.system_id}"
    catalog = f"{system_url}/a2a-agents"
    agent_url = f"/api/v1/admin/agents/{world.agent_id}"
    async with admin_client() as admin:
        # The system's own address and token are what every agent inherits.
        assert (await admin.put(system_url, json={
            "name": "Почемучка", "description": "Портал поручений", "slug": "portal", "protocol": "a2a",
            "a2a_confirmation_enabled": True, "a2a_input_enabled": True,
        })).raise_for_status()
        targets = []
        for slug in ("knowledge", "analytics", "restricted"):
            target = (await admin.post(catalog, json={
                "name": f"Исполнитель {slug}", "description": f"Компетенция {slug}", "slug": slug,
            })).raise_for_status().json()
            assert target["endpoint"] is None
            targets.append(target)
        # Agents of one system differ by their slug, not by an address.
        assert (await admin.post(catalog, json={
            "name": "Дубликат", "description": "Тот же слаг", "slug": "knowledge",
        })).status_code == 409
        listed = (await admin.get(systems)).raise_for_status().json()
        assert listed[0]["a2a_agents"] == sorted(targets, key=lambda item: item["name"])
        agent_body = {
            "name": "Помощник", "internal_bot_id": str(world.internal.id),
            "external_system_id": world.system_id,
        }
        allowed = [target["id"] for target in targets[:2]]
        response = await admin.put(agent_url, json=agent_body | {"a2a_target_ids": [2_147_483_647]})
        assert response.status_code == 422
        response = await admin.put(agent_url, json=agent_body | {"a2a_target_ids": allowed})
        assert response.raise_for_status().json()["a2a_target_ids"] == allowed

        # Reproduce integrations saved before the A2A address was validated.
        legacy_url = "https://portal.test/api/v1/integrations/assignments"
        async with world.sessions.begin() as session:
            if own_endpoint:
                target = await session.get(ExternalA2AAgent, targets[1]["id"])
                target.endpoint, target.token = legacy_url, "portal-token"
                target.a2a_source = "clouds:express"
            else:
                system = await session.get(NotificationIntegration, world.system_id)
                system.outbound_url = legacy_url

        llm = ScriptedLLM(
            {"task": {"text": "Вычисли 21 × 2", "target": targets[2]["id"]}},
            {"task": {"text": "Вычисли 21 × 2", "target": targets[1]["id"]}},
            {"message": "Ответ 42."},
        )
        assert await message(world, world.chat_a, "Посчитай через аналитику.")
        await process(world, llm, world.botx)
        assert len(llm.calls) == 2
        system_prompt = llm.system_prompt(0)
        assert all(target["description"] in system_prompt for target in targets[:2])
        assert targets[2]["description"] not in system_prompt
        assert "https://portal.test" not in system_prompt
        assert world.portal.received_paths == ["/api/v1/a2a/tasks"]

        async with world.sessions() as session:
            task = await one(session, AgentTask)
        selected = {"id": targets[1]["id"], "name": targets[1]["name"], "slug": "analytics"}
        # The chosen agent's slug travels to the external system.
        assert task.a2a_target == selected | {
            "endpoint": legacy_url,
        } | ({} if own_endpoint else {"shared_connection": True})
        assert world.portal.requests[0]["agent"] == "analytics"
        assert world.portal.requests[0].get("allow_confirmation", False) is not own_endpoint
        assert world.portal.requests[0].get("allow_input", False) is not own_endpoint
        if not own_endpoint:
            (await admin.put(system_url, json={
                "name": "Почемучка", "description": "Портал поручений",
                "outbound_url": "https://portal.test/api/v1/a2a/tasks",
            })).raise_for_status()
        result = ["результат", 42] if own_endpoint else {"total": 42}
        world.portal.poll_responses = [httpx.Response(200, json={
            "event_id": "external-result", "task_id": task.task_id, "conversation_id": task.conversation_id,
            "status": "succeeded", "result": result,
        })]
        await make_actions_due(world)
        await deliver_all(world, world.botx)
        await process(world, llm, world.botx)
        assert world.portal.polls == [task.task_id]
        assert llm.envelope(2)["wake"]["result"] == result
        assert world.botx.sent[-1].body == "Ответ 42."
        journal = (await admin.get(agent_url + "/journal")).raise_for_status().json()
        assert journal["entries"][0]["task"]["a2a_target"] == selected

        # Explicitly empty bindings disable delegation, including the old per-bot fallback.
        assert (await admin.put(agent_url, json=agent_body | {"a2a_target_ids": []})).is_success
        assert await message(world, world.chat_b, "Отправь ещё раз.")
        denied = ScriptedLLM(*[{"task": {"text": "старый маршрут"}}] * 3)
        await process(world, denied, world.botx)
        assert world.portal.received_paths == ["/api/v1/a2a/tasks"]
        journal = (await admin.get(agent_url + "/journal")).raise_for_status().json()
        newest = journal["entries"][0]["event"]
        assert (newest["text"], newest["status"]) == ("Отправь ещё раз.", "failed")

        # Leaving A2A deletes the inherited agents, and only with a confirmation.
        rest = {"name": "Почемучка", "description": "Портал поручений", "slug": "portal", "protocol": "rest"}
        assert (await admin.put(system_url, json=rest)).status_code == 409
        assert (await admin.put(system_url, json=rest | {"delete_a2a_agents": True})).raise_for_status()
        assert (await admin.get(systems)).json()[0]["a2a_agents"] == []


@pytest.mark.parametrize("path", ["", "/api/v1/integrations/durable-runs", "/api/v1/integrations/assignments"])
async def test_a2a_system_rejects_alias_on_save_and_resolves_existing_address(world, path):
    url = f"/api/v1/admin/notification-integrations/{world.system_id}"
    address = "https://portal.test" + path
    setup = {"name": "Почемучка", "description": "Портал", "slug": "portal", "protocol": "a2a"}
    async with admin_client() as admin:
        response = await admin.put(url, json=setup | {"outbound_url": address})
        assert response.status_code == 422
        assert "https://portal.test/api/v1/a2a/tasks" in response.json()["detail"]
        (await admin.put(url, json=setup)).raise_for_status()

    async with world.sessions.begin() as session:
        system = await session.get(NotificationIntegration, world.system_id)
        system.outbound_url = address
    await delegate(world)
    await deliver_all(world, world.botx)
    assert world.portal.received_paths == ["/api/v1/a2a/tasks"]
    async with world.sessions() as session:
        assert (await one(session, AgentTask)).status == "submitted"


@pytest.mark.parametrize(("auth_type", "token"), [
    ("bearer", "mlp_int_test-key"),
    ("api_key", "service-key"),
    ("none", None),
])
async def test_a2a_uses_saved_auth_without_a_source_override(world, auth_type, token):
    url = f"/api/v1/admin/notification-integrations/{world.system_id}"
    async with admin_client() as admin:
        (await admin.put(url, json={
            "name": "Почемучка", "description": "Портал", "slug": "portal", "protocol": "a2a",
            "outbound_auth_type": auth_type, "outbound_token": token, "a2a_source": None,
        })).raise_for_status()
    world.portal.connector = None
    world.portal.auth_type = auth_type
    world.portal.routes["/api/v1/a2a/tasks"] = token
    _, task = await delegate(world)
    await deliver_all(world, world.botx)
    await make_actions_due(world)
    await deliver_all(world, world.botx)
    assert "source" not in world.portal.requests[0]
    assert world.portal.polls == [task.task_id]


def reload_agent_settings(monkeypatch):
    """Apply a fresh Settings object to every module of the split agent runtime."""
    fresh = type(main.settings)(_env_file=None)
    for module in (a2a, agent_delivery, agent_events, agent_llm, agent_passes, agent_worker):
        monkeypatch.setattr(module, "settings", fresh)


@pytest.fixture(params=["absent", "broken", "plausible"])
def connection_environment(request, monkeypatch):
    legacy_settings = {
        "GATEWAY_AGENT_LLM_BASE_URL": ("ftp://broken.invalid", "https://llm.test/v1"),
        "GATEWAY_AGENT_LLM_MODEL": ("bad-model", "gpt-4o-mini"),
        "GATEWAY_AGENT_LLM_API_KEY": ("bad-env-key", "sk-llm-secret"),
        "GATEWAY_AGENT_LLM_CONNECTOR": ("unknown", "litellm_http"),
        "GATEWAY_AGENT_LLM_TIMEOUT": ("bad-timeout", "1"),
        "GATEWAY_AGENT_LLM_CA_BUNDLE": ("/missing-ca.pem", "/env-ca.pem"),
        "A2A_API_URL": ("ftp://broken.invalid", "https://portal.test"),
        "A2A_TOKEN": ("bad-env-token", "portal-token"),
        "GATEWAY_KOPATYCH_CONNECTOR_ID": ("broken", "express"),
        "GATEWAY_KOPATYCH_USER_TOKENS": ("not-json", "{}"),
        "HTTPS_PROXY": ("bad://proxy.invalid", "http://proxy.invalid:8080"),
        "ALL_PROXY": ("bad://proxy.invalid", "http://proxy.invalid:8080"),
    }
    for name, (broken, plausible) in legacy_settings.items():
        monkeypatch.delenv(name, raising=False)
        if request.param != "absent":
            monkeypatch.setenv(name, broken if request.param == "broken" else plausible)
    reload_agent_settings(monkeypatch)


@pytest.mark.usefixtures("connection_environment")
@pytest.mark.parametrize("damage", [
    pytest.param({"outbound_url": None}, id="missing-url"),
    pytest.param({"outbound_url": "ftp://portal.test/tasks"}, id="invalid-url"),
    pytest.param({"outbound_token": None}, id="missing-token"),
    pytest.param({"outbound_token": "broken\r\nheader"}, id="malformed-token"),
    pytest.param({"outbound_auth_type": "unknown"}, id="unknown-auth-type"),
    pytest.param({"a2a_source": "broken\r\nheader"}, id="malformed-source"),
])
async def test_a2a_corrupted_db_configuration_stops_before_http(world, monkeypatch, damage, caplog):
    caplog.set_level(logging.INFO, logger=agents.logger.name)
    _, task = await delegate(world)
    async with world.sessions.begin() as session:
        await session.execute(update(NotificationIntegration).where(
            NotificationIntegration.id == world.system_id,
        ).values(**damage))

    def unexpected_request(request):
        pytest.fail(f"Invalid A2A configuration reached HTTP: {request.url}")

    monkeypatch.setattr(world.portal, "handler", unexpected_request)
    await deliver_all(world, world.botx)
    assert "stage=resolve_connection http_status=None code='portal_not_configured'" in caplog.text
    assert "A2A request POST" not in caplog.text
    async with world.sessions() as session:
        stored = await session.get(AgentTask, task.id)
        action = await one(session, AgentAction, AgentAction.kind == "submit_task")
        assert stored.status == "delivery_failed" and stored.result["error"]["code"] == "portal_not_configured"
        assert action.status == "failed" and action.attempts == 1
        assert not await fetch(session, AgentAction, AgentAction.kind == "poll_task")


@pytest.mark.usefixtures("connection_environment")
async def test_a2a_bad_saved_token_on_submit_and_poll_recovers_using_db(world, monkeypatch):
    _, task = await delegate(world)
    observed = []
    portal_handler = world.portal.handler

    def reject_wrong_token(request):
        authorization = request.headers.get("Authorization")
        observed.append((request.method, authorization))
        if authorization != "Bearer portal-token":
            return httpx.Response(401, json={"detail": "Invalid A2A credentials"})
        return portal_handler(request)

    monkeypatch.setattr(world.portal, "handler", reject_wrong_token)
    for kind, failed_status in (("submit_task", "delivery_failed"), ("poll_task", "poll_failed")):
        async with world.sessions.begin() as session:
            system = await session.get(NotificationIntegration, world.system_id)
            system.outbound_token = "wrong-db-token"
            if kind == "poll_task":
                poll = await one(session, AgentAction, AgentAction.kind == kind)
                poll.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
        await deliver_all(world, world.botx)
        async with world.sessions.begin() as session:
            stored = await session.get(AgentTask, task.id)
            action = await one(session, AgentAction, AgentAction.kind == kind)
            assert stored.status == failed_status
            assert action.status == "failed" and action.attempts == 1
            assert "Invalid A2A credentials" in action.last_error
            system = await session.get(NotificationIntegration, world.system_id)
            system.outbound_token = "portal-token"
            await agents.retry_action(session, action.id)
        await deliver_all(world, world.botx)

    assert observed == [
        ("POST", "Bearer wrong-db-token"), ("POST", "Bearer portal-token"),
        ("GET", "Bearer wrong-db-token"), ("GET", "Bearer portal-token"),
    ]
    assert list(world.portal.accepted) == [task.task_id]


@pytest.mark.usefixtures("connection_environment")
async def test_a2a_removed_system_stops_polling_without_resubmitting(world, monkeypatch):
    _, task = await delegate(world)
    await deliver_all(world, world.botx)
    async with world.sessions.begin() as session:
        await session.delete(await session.get(NotificationIntegration, world.system_id))

    def unexpected_request(request):
        pytest.fail(f"Removed A2A connection reached HTTP: {request.url}")

    monkeypatch.setattr(world.portal, "handler", unexpected_request)
    await make_actions_due(world)
    await deliver_all(world, world.botx)
    async with world.sessions() as session:
        stored = await session.get(AgentTask, task.id)
        assert stored.status == "poll_failed" and stored.result["error"]["code"] == "portal_not_configured"
    assert not world.portal.polls and len(world.portal.requests) == 1


@pytest.mark.usefixtures("connection_environment")
@pytest.mark.parametrize(("damage", "error", "requests_before_repair"), [
    ({"base_url": "ftp://llm.test/v1"}, "Invalid LLM base URL", 0),
    ({"ca_bundle": "invalid PEM"}, "Некорректный PEM", 0),
    ({"connector": "unknown"}, "тип LLM-подключения", 0),
    ({"auth_scheme": "bad"}, "схема авторизации", 0),
    ({"timeout_seconds": 0}, "Таймаут", 0),
    ({"api_key": "broken\r\nheader"}, "Invalid LLM authentication header value", 0),
    ({"api_key": None}, "llm_authentication", 1),
    ({"api_key": "wrong-db-key"}, "llm_authentication", 1),
])
async def test_llm_corrupted_db_configuration_does_not_fallback(world, damage, error, requests_before_repair):
    llm = await create_llm(world)
    async with world.sessions.begin() as session:
        agent = await session.get(Agent, world.agent_id)
        agent.llm_id = llm["id"]

    registry = agents.LLMRegistry(world.sessions)
    try:
        await registry.client_for(llm["id"])
        async with world.sessions.begin() as session:
            record = await session.get(AgentLLM, llm["id"])
            original = {field: getattr(record, field) for field in damage}
            for field, value in damage.items():
                setattr(record, field, value)
        if requests_before_repair:
            world.llm_endpoint.scripted = [httpx.Response(401, json={"error": {"message": "Invalid key"}})]

        await message(world, world.chat_a, "запусти поручение")
        assert await agents.process_next_event(world.sessions, registry)
        assert len(world.llm_endpoint.requests) == requests_before_repair
        if requests_before_repair:
            headers = world.llm_endpoint.requests[0]["headers"]
            assert headers.get("x-litellm-api-key") == damage.get("api_key")
        else:
            async with admin_client() as admin:
                check = (await admin.post(f"/api/v1/admin/llms/{llm['id']}/check")).raise_for_status().json()
            assert check["status"] == "unavailable" and error in check["error"]
            assert not world.llm_endpoint.requests
        async with world.sessions.begin() as session:
            failed = await one(session, AgentPass)
            assert failed.status == "error" and error in failed.error
            assert not await fetch(session, AgentAction)
            record = await session.get(AgentLLM, llm["id"])
            for field, value in original.items():
                setattr(record, field, value)
            await agents.retry_event(session, failed.event_id)
        assert await agents.process_next_event(world.sessions, registry)
        assert world.llm_endpoint.requests[-1]["headers"]["x-litellm-api-key"] == "sk-llm-secret"
        async with world.sessions() as session:
            assert (await one(session, AgentPass)).status == "decision_saved"
    finally:
        await registry.aclose()


async def test_exhausted_event_attempts_land_in_the_dead_letter_queue(world, monkeypatch):
    monkeypatch.setattr(main.settings, "agent_event_max_attempts", 2)
    assert await message(world, world.chat_a, "зацикленный вопрос")
    async with world.sessions.begin() as session:
        event = await one(session, AgentEvent)
        event.attempts = 2
        event.not_before = datetime.now(UTC) - timedelta(seconds=1)
        event_id = event.id

    # The exhausted event is retired instead of being claimed again forever.
    assert await agents.process_next_event(world.sessions, None) is False
    async with world.sessions() as session:
        event = await session.get(AgentEvent, event_id)
        assert event.status == "dead" and event.error == "attempts_exhausted"
        assert event.processed_at is not None

    # An operator can revive it; the attempt budget starts over.
    async with world.sessions.begin() as session:
        revived = await agents.retry_event(session, event_id)
        assert revived.status == "pending" and revived.attempts == 0 and revived.error is None


async def test_a2a_agents_exist_only_on_a2a_systems_and_inherit_the_connection(world):
    systems = "/api/v1/admin/notification-integrations"
    system_url = f"{systems}/{world.system_id}"
    catalog = f"{system_url}/a2a-agents"
    async with admin_client() as admin:
        # The world's system is a legacy one: an agent needs an A2A system to inherit from.
        assert (await admin.post(catalog, json={
            "name": "Исполнитель", "description": "Компетенция", "slug": "knowledge",
        })).status_code == 422
        assert (await admin.put(system_url, json={
            "name": "Почемучка", "description": "Портал поручений", "slug": "portal", "protocol": "a2a",
        })).raise_for_status()
        created = (await admin.post(catalog, json={
            "name": "Исполнитель", "description": "Компетенция", "slug": "knowledge",
        })).raise_for_status().json()
        assert created["slug"] == "knowledge" and created["endpoint"] is None
        # The slug is the agent's identity and can be renamed; the connection stays inherited.
        renamed = (await admin.put(f"{catalog}/{created['id']}", json={
            "name": "Исполнитель", "description": "Компетенция", "slug": "docs",
        })).raise_for_status().json()
        assert renamed["slug"] == "docs"

        # A legacy agent with its own route migrates to the system connection on save.
        async with world.sessions.begin() as session:
            session.add(ExternalA2AAgent(
                integration_id=world.system_id, name="Старый", description="Прежний маршрут",
                endpoint="https://portal.test/old/tasks", token="old-token",
            ))
        listed = (await admin.get(systems)).raise_for_status().json()[0]["a2a_agents"]
        legacy = next(item for item in listed if item["name"] == "Старый")
        migrated = (await admin.put(f"{catalog}/{legacy['id']}", json={
            "name": "Старый", "description": "Прежний маршрут", "slug": "legacy",
        })).raise_for_status().json()
        assert migrated["endpoint"] is None


async def test_a2a_agent_uses_external_system_address_and_rotated_token(world):
    systems_url = "/api/v1/admin/notification-integrations"
    system_url = f"{systems_url}/{world.system_id}"
    target_url = f"{system_url}/a2a-agents"
    agent_url = f"/api/v1/admin/agents/{world.agent_id}"
    path = "/knowledge/tasks"
    setup = {
        "name": "Исполнитель", "description": "Обрабатывает документы", "slug": "knowledge",
        "protocol": "a2a", "outbound_url": f"https://portal.test{path}",
        "outbound_auth_type": "bearer", "outbound_token": "first-token", "verify_tls": False,
    }
    async with admin_client() as admin:
        (await admin.put(system_url, json=setup)).raise_for_status()
        target = (await admin.post(target_url, json={
            "name": "Знания", "description": "Отвечает по базе документов", "slug": "documents",
        })).raise_for_status().json()
        assert target["endpoint"] is None and target["slug"] == "documents"
        # A second agent of the same system is fine with its own slug.
        second = (await admin.post(target_url, json={
            "name": "Второй", "description": "Ещё компетенция", "slug": "search",
        })).raise_for_status().json()
        assert second["id"] != target["id"]
        assert (await admin.post(target_url, json={"name": "Дубликат", "description": "Тот же слаг", "slug": "documents"})).status_code == 409
        assert "first-token" not in (await admin.get(systems_url)).text
        (await admin.put(agent_url, json={
            "name": "Помощник", "internal_bot_id": str(world.internal.id), "a2a_target_ids": [target["id"]],
        })).raise_for_status()

        llm = ScriptedLLM({"task": {"text": "Проверь документ", "target": target["id"]}})
        assert await message(world, world.chat_a, "Проверь документ.")
        assert await agents.process_next_event(world.sessions, llm)

        world.portal.routes[path] = "rotated-token"
        (await admin.patch(f"{system_url}/access-token", json={
            "outbound_auth_type": "bearer", "outbound_token": "rotated-token",
        })).raise_for_status()
        async with world.sessions() as session:
            task = await one(session, AgentTask)
        _, client = await agents._task_client(world.sessions, task.task_id)
        assert client.system.verify_tls is False
        await deliver_all(world, world.botx)
        assert world.portal.received_paths == [path]
        assert world.portal.requests[0]["agent"] == "documents"

        new_path = "/knowledge/new/tasks"
        world.portal.routes[new_path] = "rotated-token"
        moved = {key: value for key, value in setup.items() if key != "outbound_token"}
        (await admin.put(system_url, json=moved | {"outbound_url": f"https://portal.test{new_path}"})).raise_for_status()
        assert await message(world, world.chat_b, "Проверь следующий документ.")
        llm = ScriptedLLM({"task": {"text": "Проверь следующий документ", "target": target["id"]}})
        await process(world, llm, world.botx)
        assert world.portal.received_paths == [path, new_path]
        assert world.portal.requests[1]["agent"] == "documents"


async def test_admin_agent_prompt_requires_matching_revision_and_keeps_history(world):
    async with admin_client() as admin:
        assert (await admin.get("/api/v1/admin/agents", headers={"X-Admin-Token": "wrong"})).status_code == 401
        created = await admin.post("/api/v1/admin/agents", json={
            "name": "Второй агент", "internal_bot_id": str(world.internal.id), "prompt": "Нельзя дважды",
        })
        assert created.status_code == 409  # the bot already has an agent
        [info] = (await admin.get("/api/v1/admin/agents")).json()
        assert info["id"] == world.agent_id and info["prompt_revision"] == 1
        assert info["botx_id"] == str(world.bot_id) and info["llm_configured"] is False
        url = f"/api/v1/admin/agents/{world.agent_id}"
        detail = (await admin.get(url)).json()
        assert detail["prompt"] == "Ты — помощник команды." and detail["updated_by"] == "admin"
        assert (detail["open_tasks"], detail["pending_events"], detail["conversations"]) == (0, 0, 0)
        assert (await admin.get("/api/v1/admin/agents/999999")).status_code == 404

        base = {"name": "Помощник", "internal_bot_id": str(world.internal.id), "author": "Иванов"}
        # Prompt changes need the revision the editor loaded; blank prompts are refused.
        assert (await admin.put(url, json=base | {"prompt": "Новый"})).status_code == 422
        assert (await admin.put(url, json=base | {"prompt": "  ", "expected_revision": 1})).status_code == 422
        stale = await admin.put(url, json=base | {"prompt": "Правка Петрова", "expected_revision": 5})
        assert stale.status_code == 409
        assert stale.json()["detail"] == {
            "code": "revision_conflict", "message": "Промпт уже изменён. Загрузите актуальную версию.",
            "current_revision": 1, "current_prompt": "Ты — помощник команды.",
        }
        # Name-only edits do not touch the prompt.
        renamed = await admin.put(url, json=base | {"name": "Ассистент"})
        assert renamed.status_code == 200 and renamed.json()["prompt_revision"] == 1
        updated = await admin.put(url, json=base | {"name": "Ассистент", "prompt": "Правка Иванова", "expected_revision": 1})
        assert updated.status_code == 200
        assert updated.json()["prompt_revision"] == 2 and updated.json()["updated_by"] == "Иванов"
        again = await admin.put(url, json=base | {"name": "Ассистент", "prompt": "Правка Иванова", "expected_revision": 1})
        assert again.status_code == 409 and again.json()["detail"]["current_prompt"] == "Правка Иванова"
        for revision, prompt in ((2, "Правка Петрова"), (3, "Правка Иванова")):
            response = await admin.put(url, json=base | {"name": "Ассистент", "prompt": prompt, "expected_revision": revision})
            assert response.status_code == 200 and response.json()["prompt_revision"] == revision + 1
        assert (await admin.get(url)).json()["prompt"] == "Правка Иванова"
        assert (await admin.delete(url)).status_code == 204
        assert (await admin.get(url)).status_code == 404
    async with world.sessions() as session:
        assert not await fetch(session, AgentPromptRevision)
        assert not await fetch(session, Agent)


async def test_admin_journal_and_retry_endpoints(world):
    llm = ScriptedLLM(
        {"message": "Привет."},                          # message → reply
        llm_outage(), llm_outage(), llm_outage(),        # message → permanent failure
        {"message": "Ок.", "task": {"text": "задача"}},  # message → reply + task
        {"message": "Теперь получилось."},              # retried event → reply
    )
    for text in ("первый", "неудачный", "третий"):
        await message(world, world.chat_a, text)
    while await agents.process_next_event(world.sessions, llm):
        pass
    await deliver_all(world, world.botx)
    async with admin_client() as admin:
        url = f"/api/v1/admin/agents/{world.agent_id}"
        journal = (await admin.get(url + "/journal")).json()
        assert journal["next_before_id"] is None
        assert [(e["event"]["kind"], e["event"]["status"], e["event"]["chat_id"]) for e in journal["entries"]] == [
            ("message", "done", str(world.chat_a)), ("message", "failed", str(world.chat_a)),
            ("message", "done", str(world.chat_a)),
        ]
        newest = journal["entries"][0]
        assert newest["event"]["text"] == "третий" and newest["event"]["attempts"] == 1
        assert newest["pass"]["prompt_revision"] == 1 and newest["pass"]["model"] == "test-model"
        assert newest["pass"]["decision"]["task"] == {"text": "задача"}
        assert [(a["kind"], a["status"], a["text"]) for a in newest["actions"]] == [
            ("send_message", "completed", "Ок."), ("submit_task", "completed", None), ("poll_task", "pending", None),
        ]
        assert newest["task"]["text"] == "задача" and newest["task"]["status"] == "submitted"
        oldest = journal["entries"][2]
        assert oldest["actions"][0]["delivered_message_id"] == str(world.botx.sent[0].message_id)
        failed = journal["entries"][1]
        assert failed["pass"]["status"] == "error" and failed["pass"]["attempts"] == 3
        assert failed["event"]["error"].startswith("LLM provider is unavailable")
        assert (await admin.get(url + "/journal?before_id=3")).json()["entries"][0]["event"]["text"] == "неудачный"
        older = (await admin.get(url + "/journal?before_id=2")).json()
        assert [e["event"]["text"] for e in older["entries"]] == ["первый"] and older["next_before_id"] is None
        assert (await admin.get(url + "/journal?before_id=1")).json() == {"entries": [], "next_before_id": None}
        tasks = (await admin.get(url + "/tasks")).json()
        assert [(t["status"], t["text"], t["chat_id"], t["initiator_huid"]) for t in tasks] == [
            ("submitted", "задача", str(world.chat_a), world.user_a),
        ]
        # Retries: only failed or uncertain work may be re-queued.
        assert (await admin.post(f"{url}/events/{failed['event']['id']}/retry")).json() == {"status": "pending"}
        assert (await admin.post(f"{url}/events/{newest['event']['id']}/retry")).status_code == 409
        assert (await admin.post(f"{url}/events/999999/retry")).status_code == 404
        action_id = newest["actions"][0]["id"]
        assert (await admin.post(f"{url}/actions/{action_id}/retry")).status_code == 409
        assert (await admin.post(f"{url}/actions/999999/retry")).status_code == 404
        assert (await admin.get(url)).json()["pending_events"] == 1
    assert await agents.process_next_event(world.sessions, llm)
    await deliver_all(world, world.botx)
    assert world.botx.sent[-1].body == "Теперь получилось."
    async with admin_client() as admin:
        journal = (await admin.get(f"/api/v1/admin/agents/{world.agent_id}/journal")).json()
        assert [e["event"]["status"] for e in journal["entries"]] == ["done", "done", "done"]
        # The retried event keeps its pass row; attempts accumulate across runs.
        assert journal["entries"][1]["pass"]["attempts"] == 4 and journal["entries"][1]["pass"]["error"] is None


async def test_rebinding_the_agent_to_another_bot_stales_its_timers(world):
    llm = ScriptedLLM({"message": "Напомню.", "next_wake_at": in_an_hour()})
    await message(world, world.chat_a, "напомни")
    await process(world, llm, world.botx)
    other_bot = uuid4()
    async with world.sessions.begin() as session:
        session.add(Bot(id=other_bot, name="Другой бот"))
        await session.flush()
        other = InternalBot(name="Другой бот", template_id="agent", botx_id=other_bot)
        session.add(other)
        await session.flush()
        other_id = other.id
    async with admin_client() as admin:
        response = await admin.put(f"/api/v1/admin/agents/{world.agent_id}", json={
            "name": "Помощник", "internal_bot_id": str(other_id),
        })
        assert response.status_code == 200 and response.json()["botx_id"] == str(other_bot)
    await fire_timers(world)
    assert await agents.process_next_event(world.sessions, llm)
    assert len(llm.calls) == 1, "a timer of a dialog the agent no longer serves must not fire"
    async with world.sessions() as session:
        conversation = await one(session, AgentConversation)
        assert conversation.next_wake_at is None and conversation.schedule_version == 2
        assert (await one(session, AgentEvent, AgentEvent.kind == "timer")).status == "skipped"


# --------------------------------------------------------------------------------------
# Template behaviour at the ingress
# --------------------------------------------------------------------------------------


def request_for(world, text, *, chat_type="personal", internal_id=None, metadata=None) -> HandlerRequest:
    return HandlerRequest(
        bot_id=str(world.bot_id), chat_id=str(world.chat_a), chat_type=chat_type, user_id=world.user_a,
        message_id=str(uuid4()), text=text, metadata=metadata or {},
        internal_bot_id=str(internal_id or world.internal.id),
    )


async def test_agent_template_records_events_and_guards_unbound_bots(world):
    template = BaseBot()
    assert "Неизвестная команда" in (await template.dispatch(request_for(world, "/нет-такой-команды"))).text
    assert "Напишите сообщение" in (await template.dispatch(request_for(world, "/help"))).text
    # Group messages reach the agent only when the bot is mentioned or replied to.
    assert (await template.dispatch(request_for(world, "флуд", chat_type="group"))).text is None
    assert (await template.dispatch(request_for(world, "@бот привет", chat_type="group"))).text is None
    assert (await template.dispatch(request_for(
        world, "@бот привет", chat_type="group", metadata={"is_mentioned": True},
    ))).text is None
    async with world.sessions() as session:
        events = await fetch(session, AgentEvent)
        assert [(e.kind, e.payload["text"], e.payload["chat_type"]) for e in events] == [
            ("message", "@бот привет", "group"),
        ]
        assert events[0].payload["identity"] == {"ad_login": None, "ad_domain": None}
        assert events[0].payload["referenced_context"] is None
    # Without an agent the user gets an explanation instead of silence.
    async with world.sessions.begin() as session:
        unbound = InternalBot(name="Без агента", template_id="agent")
        session.add(unbound)
        await session.flush()
        unbound_id = unbound.id
    reply = await template.dispatch(request_for(world, "привет", internal_id=unbound_id))
    assert reply.text == "Я принимаю только команды. Обычные сообщения читать не умею."
    async with world.sessions() as session:
        assert len(await fetch(session, AgentEvent)) == 1


# --------------------------------------------------------------------------------------
# Model connections (AI section) and per-agent LLM clients
# --------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://portal.test/api/v1/a2a/tasks", "http://portal.test/api/v1/a2a/tasks"),
        # The Kopatych integration stores the legacy assignments URL; A2A lives beside it.
        ("http://portal.test:8080/api/v1/integrations/assignments", "http://portal.test:8080/api/v1/a2a/tasks"),
        ("http://portal.test/api/v1/integrations/assignments/", "http://portal.test/api/v1/a2a/tasks"),
        ("http://portal.test/api/v1/a2a", "http://portal.test/api/v1/a2a/tasks"),
        ("http://portal.test/api/v1", "http://portal.test/api/v1/a2a/tasks"),
        ("http://portal.test", "http://portal.test/api/v1/a2a/tasks"),
    ],
)
def test_a2a_tasks_url_resolves_the_portal_route(url, expected):
    assert agents.a2a_tasks_url(url) == expected


def test_a2a_tasks_url_rejects_credentials_and_parameters():
    for bad in ("http://u:p@portal.test/api/v1/a2a/tasks", "http://portal.test/api/v1/a2a/tasks?x=1",
                "http://portal.test/api/v1/a2a/tasks#frag"):
        with pytest.raises(ValueError):
            agents.a2a_tasks_url(bad)

async def create_llm(world, **overrides) -> dict:
    body = {
        "name": "GPT", "base_url": "https://llm.test/v1/",
        "model": "gpt-4o-mini", "api_key": "sk-llm-secret", **overrides,
    }
    async with admin_client() as admin:
        response = await admin.post("/api/v1/admin/llms", json=body)
        assert response.status_code == 201, response.text
        return response.json()


async def test_llm_connections_are_managed_and_checked_like_the_portal(world):
    async with admin_client() as admin:
        url = "/api/v1/admin/llms"
        assert (await admin.get(url)).json() == []
        assert (await admin.post(url, json={"name": "X", "base_url": "ftp://llm.test", "model": "m"})).status_code == 422
        assert (await admin.post(url, json={"name": "X", "base_url": "https://u:p@llm.test", "model": "m"})).status_code == 422
        assert (await admin.post(url, json={"name": "X", "base_url": "https://llm.test", "model": "  "})).status_code == 422
        assert (await admin.post(url, json={"name": "  ", "base_url": "https://llm.test", "model": "m"})).status_code == 422
        assert (await admin.post(url, json={"name": "X", "connector": "grpc", "base_url": "https://llm.test", "model": "m"})).status_code == 422
        assert (await admin.post(url, json={
            "name": "X", "base_url": "https://llm.test", "model": "m", "ca_bundle": "/path/from/old/env",
        })).status_code == 422
        created = await admin.post(url, json={
            "name": "GPT", "connector": "openai_http", "base_url": "https://llm.test/v1/",
            "model": "gpt-4o-mini", "api_key": "sk-llm-secret",
        })
        info = created.json()
        assert info["connector"] == "openai_http" and info["connector_name"] == "OpenAI-совместимый"
        assert info["base_url"] == "https://llm.test/v1" and info["has_key"] is True
        assert "sk-llm-secret" not in created.text  # the key is never echoed back
        assert (await admin.get(url)).json()[0]["agents"] == []

        # The check sends a minimal completion through the runtime adapter.
        world.llm_endpoint.content = '{"message":"ok"}'
        check = await admin.post(f"{url}/{info['id']}/check")
        assert check.status_code == 200 and check.json()["status"] == "healthy"
        assert check.json()["model"] == "served-model" and check.json()["latency_ms"] >= 0
        request = world.llm_endpoint.requests[-1]
        assert request["url"] == "https://llm.test/v1/chat/completions"
        assert request["headers"]["authorization"] == "Bearer sk-llm-secret"
        assert request["body"]["model"] == "gpt-4o-mini"
        assert request["body"]["response_format"]["type"] == "json_schema"
        assert request["body"]["max_tokens"] == main.settings.agent_llm_max_tokens
        # A rate limit prevents a complete check.
        world.llm_endpoint.scripted = [httpx.Response(429, headers={"Retry-After": "3"}, json={"error": {"message": "slow"}})]
        degraded = (await admin.post(f"{url}/{info['id']}/check")).json()
        assert degraded["status"] == "degraded" and "rate limit" in degraded["warning"]
        world.llm_endpoint.scripted = [httpx.Response(401, json={"error": {"message": "Incorrect API key provided: sk-llm-secret"}})]
        unavailable = (await admin.post(f"{url}/{info['id']}/check")).json()
        assert unavailable["status"] == "unavailable" and "[llm_authentication]" in unavailable["error"]
        assert "sk-llm-secret" not in unavailable["error"]
        assert (await admin.post(f"{url}/999999/check")).status_code == 404

        # LiteLLM uses its own header instead of Authorization.
        lite = (await admin.post(url, json={
            "name": "Lite", "base_url": "https://llm.test/litellm",
            "model": "claude", "api_key": "lk-1",
        })).json()
        assert lite["connector_name"] == "LiteLLM"
        await admin.post(f"{url}/{lite['id']}/check")
        headers = world.llm_endpoint.requests[-1]["headers"]
        assert headers["x-litellm-api-key"] == "lk-1" and "authorization" not in headers
        assert world.llm_endpoint.requests[-1]["url"] == "https://llm.test/litellm/chat/completions"
        lite_body = {"name": "Lite", "base_url": lite["base_url"], "model": "claude"}
        updated = await admin.put(f"{url}/{lite['id']}", json=lite_body | {
            "auth_header_name": "Authorization", "auth_scheme": "bearer", "api_key": "Bearer lk-1",
        })
        assert updated.json()["auth_header_name"] == "Authorization"
        assert (await admin.post(f"{url}/{lite['id']}/check")).json()["status"] == "healthy"
        headers = world.llm_endpoint.requests[-1]["headers"]
        assert headers["x-litellm-api-key"] == "lk-1" and "authorization" not in headers
        assert (await admin.put(f"{url}/{lite['id']}", json=lite_body)).json()["auth_header_name"] == "Authorization"

        # Updates: a blank key keeps the stored one, clear_api_key removes it, a new key rotates it.
        body = {"name": "GPT", "base_url": "https://llm.test/v1", "model": "gpt-4o"}
        assert (await admin.put(f"{url}/{info['id']}", json=body)).json()["has_key"] is True
        assert (await admin.put(f"{url}/{info['id']}", json=body | {"clear_api_key": True})).json()["has_key"] is False
        rotated = (await admin.put(f"{url}/{info['id']}", json=body | {"api_key": "sk-new"})).json()
        assert rotated["has_key"] is True and rotated["model"] == "gpt-4o" and rotated["connector"] == "openai_http"
        assert (await admin.put(f"{url}/999999", json=body)).status_code == 404
        assert (await admin.delete(f"{url}/{lite['id']}")).status_code == 204
        assert [item["name"] for item in (await admin.get(url)).json()] == ["GPT"]
        assert (await admin.delete(f"{url}/{lite['id']}")).status_code == 404
    async with world.sessions() as session:
        assert len(await fetch(session, AgentLLM)) == 1


async def test_agent_on_its_own_llm_connection_follows_edits_without_restart(world, monkeypatch):
    llm = await create_llm(world)
    async with admin_client() as admin:
        response = await admin.put(f"/api/v1/admin/agents/{world.agent_id}", json={
            "name": "Помощник", "internal_bot_id": str(world.internal.id), "llm_id": llm["id"],
        })
        assert response.status_code == 200, response.text
        assert response.json()["llm_name"] == "GPT" and response.json()["llm_configured"] is True
        [info] = (await admin.get("/api/v1/admin/agents")).json()
        assert info["llm_id"] == llm["id"] and info["llm_name"] == "GPT" and info["llm_model"] == "gpt-4o-mini"
        unknown = await admin.put(f"/api/v1/admin/agents/{world.agent_id}", json={
            "name": "Помощник", "internal_bot_id": str(world.internal.id), "llm_id": 999999,
        })
        assert unknown.status_code == 404

    world.llm_endpoint.content = json.dumps({"message": "ответ от gpt-4o-mini"})
    registry = agents.LLMRegistry(world.sessions)
    try:
        await message(world, world.chat_a, "вопрос")
        assert await agents.process_next_event(world.sessions, registry)
        request = world.llm_endpoint.requests[-1]
        assert request["body"]["model"] == "gpt-4o-mini" and request["headers"]["x-litellm-api-key"] == "sk-llm-secret"
        assert "authorization" not in request["headers"]
        system, envelope = request["body"]["messages"][0], json.loads(request["body"]["messages"][-1]["content"])
        assert system["role"] == "system" and "Ты — помощник команды." in system["content"]
        assert envelope["wake"]["kind"] == "message"
        # Unchanged connections reuse their client; an edited one replaces it.
        before = await registry.client_for(llm["id"])
        assert await registry.client_for(llm["id"]) is before
        async with admin_client() as admin:
            edited = await admin.put(f"/api/v1/admin/llms/{llm['id']}", json={
                "name": "GPT", "base_url": "https://llm.test/v1", "model": "gpt-4o", "api_key": "sk-2",
                "timeout_seconds": 45, "verify_tls": False,
            })
            assert edited.status_code == 200
            assert edited.json()["verify_tls"] is False and edited.json()["timeout_seconds"] == 45
        replaced = await registry.client_for(llm["id"])
        assert replaced is not before and replaced.model == "gpt-4o" and replaced.timeout == 45
        await deliver_all(world, world.botx)
        assert world.botx.sent[-1].body == "ответ от gpt-4o-mini"
        await message(world, world.chat_a, "ещё")
        assert await agents.process_next_event(world.sessions, registry)
        request = world.llm_endpoint.requests[-1]
        assert request["body"]["model"] == "gpt-4o" and request["headers"]["x-litellm-api-key"] == "sk-2"
        assert "authorization" not in request["headers"]
        async with world.sessions() as session:
            assert [p.model for p in await fetch(session, AgentPass)] == ["gpt-4o-mini", "gpt-4o"]
    finally:
        await registry.aclose()
    # Deleting the connection leaves the agent without a model and records a configuration error.
    async with admin_client() as admin:
        assert (await admin.delete(f"/api/v1/admin/llms/{llm['id']}")).status_code == 204
        info = (await admin.get(f"/api/v1/admin/agents/{world.agent_id}")).json()
        assert info["llm_id"] is None and info["llm_configured"] is False
    monkeypatch.setenv("GATEWAY_AGENT_LLM_BASE_URL", "https://llm.test/ignored")
    monkeypatch.setenv("GATEWAY_AGENT_LLM_MODEL", "ignored")
    monkeypatch.setenv("GATEWAY_AGENT_LLM_API_KEY", "ignored")
    reload_agent_settings(monkeypatch)
    request_count = len(world.llm_endpoint.requests)
    registry = agents.LLMRegistry(world.sessions)
    try:
        await message(world, world.chat_a, "вызови A2A")
        assert await agents.process_next_event(world.sessions, registry)
        assert len(world.llm_endpoint.requests) == request_count
        async with world.sessions() as session:
            failed = await session.scalar(select(AgentPass).order_by(AgentPass.id.desc()).limit(1))
            assert failed.status == "error" and failed.attempts == 0
            assert "Выберите LLM-подключение" in failed.error
    finally:
        await registry.aclose()


async def test_bot_dialog_attaches_the_agent_brain(world):
    llm = ScriptedLLM({"message": "Напомню.", "next_wake_at": in_an_hour()})
    await message(world, world.chat_a, "напомни")
    await process(world, llm, world.botx)
    async with admin_client() as admin:
        bots_url = "/api/v1/admin/internal-bots"
        agents_url = "/api/v1/admin/agents"
        # An agent created in the AI section has no bot until one is chosen for it.
        created = await admin.post(agents_url, json={"name": "Мозг", "prompt": "Думай."})
        assert created.status_code == 201 and created.json()["internal_bot_id"] is None
        brain_id = created.json()["id"]
        second = (await admin.post(bots_url, json={"name": "Второй", "template_id": "agent"})).json()
        first_body = {
            "name": "Агент", "template_id": "agent", "botx_id": str(world.bot_id),
            "external_system_id": world.system_id, "agent_id": world.agent_id,
        }
        second_body = {"name": "Второй", "template_id": "agent"}

        # Attach from the bot side; both views show the same link.
        attached = await admin.put(f"{bots_url}/{second['id']}", json=second_body | {"agent_id": brain_id})
        assert attached.status_code == 200, attached.text
        assert attached.json()["agent_id"] == brain_id and attached.json()["agent_name"] == "Мозг"
        listed = {item["id"]: item for item in (await admin.get(agents_url)).json()}
        assert listed[brain_id]["internal_bot_id"] == second["id"]
        assert (await admin.get(bots_url)).json()[-1]["agent_name"] in {"Мозг", "Помощник"}

        # One bot per agent: the brain cannot be attached to a second bot while bound.
        busy = await admin.put(f"{bots_url}/{world.internal.id}", json=first_body | {"agent_id": brain_id})
        assert busy.status_code == 409
        # One agent per bot: choosing another agent swaps the brain and unbinds the previous one.
        detached = await admin.put(f"{bots_url}/{second['id']}", json=second_body | {"agent_id": None})
        assert detached.json()["agent_id"] is None
        swapped = await admin.put(f"{bots_url}/{world.internal.id}", json=first_body | {"agent_id": brain_id})
        assert swapped.status_code == 200 and swapped.json()["agent_name"] == "Мозг"
        previous = (await admin.get(f"{agents_url}/{world.agent_id}")).json()
        assert previous["internal_bot_id"] is None and previous["botx_id"] is None
        # The unbound agent's timers are stale: they must not fire into the bot it left.
        async with world.sessions() as session:
            conversation = await one(session, AgentConversation)
            assert conversation.next_wake_at is None and conversation.schedule_version == 2
        # The new brain receives the bot's messages; the unbound one gets nothing.
        assert await dispatch.dispatch_queued_message(world.internal, world.bot_id, world.chat_b, {
            "text": "привет", "message_id": str(uuid4()), "sender_id": world.user_b,
        }) == ""
        async with world.sessions() as session:
            events = await fetch(session, AgentEvent, AgentEvent.kind == "message")
            brain_events = [e for e in events if e.conversation_id == f"{world.bot_id}:{world.chat_b}"]
            assert len(brain_events) == 1
            conversation = await session.get(AgentConversation, brain_events[0].conversation_id)
            assert conversation.agent_id == brain_id
        # Unknown agents are refused; deleting the bot removes its brain with it.
        assert (await admin.put(f"{bots_url}/{second['id']}", json=second_body | {"agent_id": 999999})).status_code == 404
        assert (await admin.delete(f"{bots_url}/{world.internal.id}")).status_code == 204
        assert (await admin.get(f"{agents_url}/{brain_id}")).status_code == 404


# --------------------------------------------------------------------------------------
# Sender identity: names, wall-clock facts and mentions
# --------------------------------------------------------------------------------------

REAL_NAME_LOOKUP = agents.lookup_display_name


async def test_sender_name_and_local_time_reach_the_model(world, monkeypatch):
    monkeypatch.setattr(main.settings, "kopatych_timezone", "Europe/Moscow")
    incoming = uuid4()
    assert await agents.record_message_event(
        world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
        chat_id=world.chat_a, chat_type="group", user_id=world.user_a, message_id=str(incoming),
        text="проверь это", sender_name="  Иванов\n  Иван ", sender_timezone="Asia/Novosibirsk",
    )
    llm = ScriptedLLM(
        {"message": "Привет!"}, {"message": "Ну что?", "next_wake_at": in_an_hour()}, {"message": "Позже."},
    )
    await process(world, llm, world.botx)
    envelope = llm.envelope(0)
    # The model sees who it talks to, with a ready-made mention for groups.
    assert envelope["sender"] == {
        "huid": world.user_a, "name": "Иванов Иван",
        "mention": f"<embed_mention>USER:{world.user_a}:Иванов Иван</embed_mention>",
    }
    # Wall-clock facts come in the speaker's device zone; "now" stays UTC ISO 8601.
    assert envelope["now_local"]["timezone"] == "Asia/Novosibirsk" and envelope["now_local"]["utc_offset"] == "+07:00"
    assert {"date", "time", "weekday"} <= envelope["now_local"].keys()
    assert datetime.fromisoformat(envelope["now"]) <= datetime.now(UTC)
    prompt = llm.system_prompt(0)
    assert "sender.mention" in prompt and "now_local" in prompt and "Фамилия Имя" in prompt
    # A nameless follow-up of the same speaker keeps the known name, and group lines carry it.
    assert await agents.record_message_event(
        world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
        chat_id=world.chat_a, chat_type="group", user_id=world.user_a, message_id=str(uuid4()), text="ну что?",
    )
    await process(world, llm, world.botx)
    assert llm.envelope(1)["sender"]["name"] == "Иванов Иван"
    assert llm.transcript(1)[0] == ("user", "[Иванов Иван] проверь это")
    # The timer wake still knows the initiator and the zone.
    await fire_timers(world)
    await process(world, llm, world.botx)
    assert llm.envelope(2)["sender"]["name"] == "Иванов Иван"
    assert llm.envelope(2)["now_local"]["timezone"] == "Asia/Novosibirsk"
    async with world.sessions() as session:
        conversation = await one(session, AgentConversation)
        assert conversation.initiator_name == "Иванов Иван" and conversation.timezone == "Asia/Novosibirsk"
        stored = await fetch(session, AgentMessage, AgentMessage.direction == "incoming")
        assert [m.sender_name for m in stored] == ["Иванов Иван", "Иванов Иван"]
        journal = await agents.agent_journal(session, world.agent_id)
        assert [entry["event"].get("sender_name") for entry in journal["entries"]] == [None, "Иванов Иван", "Иванов Иван"]


async def test_only_the_gateway_mention_reaches_botx(world):
    own = f"<embed_mention>USER:{world.user_a}:</embed_mention>"
    foreign = "<embed_mention>USER:22222222-2222-2222-2222-222222222222:Чужой</embed_mention>"
    llm = ScriptedLLM(
        {"message": f"{own} Привет, держись! {foreign}"},
        {"message": f"  {foreign}  "},  # nothing but a foreign mention: nothing is sent
        {"message": "Третье."},
    )
    for text in ("первое", "второе", "третье"):
        assert await agents.record_message_event(
            world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
            chat_id=world.chat_a, chat_type="group", user_id=world.user_a, message_id=str(uuid4()), text=text,
        )
    await process(world, llm, world.botx, passes=3)
    assert [sent.body for sent in world.botx.sent] == [f"{own} Привет, держись!", "Третье."]
    async with world.sessions() as session:
        assert [p.decision["message"] for p in await fetch(session, AgentPass)] == [
            f"{own} Привет, держись!", None, "Третье.",
        ]


async def test_personal_dialogs_offer_no_mention_and_drop_model_made_ones(world, monkeypatch):
    monkeypatch.setattr(main.settings, "kopatych_timezone", "Europe/Moscow")
    tag = f"<embed_mention>USER:{world.user_a}:Иванов Иван</embed_mention>"
    llm = ScriptedLLM({"message": f"{tag} Привет, Иванов Иван!"})
    await message(world, world.chat_a, "привет")
    await process(world, llm, world.botx)
    assert llm.envelope(0)["sender"] == {"huid": world.user_a, "name": None}
    assert world.botx.sent[0].body == "Привет, Иванов Иван!"
    # Without a device zone the gateway zone describes the wall clock.
    assert llm.envelope(0)["now_local"]["timezone"] == "Europe/Moscow"


async def test_name_is_fetched_from_cts_when_the_callback_had_none(world, monkeypatch):
    monkeypatch.setattr(agents, "lookup_display_name", REAL_NAME_LOOKUP)
    looked = []

    class FakeCTS:
        def __init__(self, **kwargs):
            self.timeout = kwargs["timeout"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def find_user_by_huid(self, huid):
            looked.append((huid, self.timeout))
            return {"name": "Иванов Иван", "public_name": "Иван"}

    monkeypatch.setattr(botx_client, "BotXClient", FakeCTS)
    template = BaseBot()
    assert (await template.on_message(request_for(world, "привет"))) is None
    assert looked == [(UUID(world.user_a), 5.0)]
    async with world.sessions() as session:
        stored_event = await one(session, AgentEvent)
        assert stored_event.payload["sender_name"] == "Иванов Иван"
        assert (await one(session, AgentMessage)).sender_name == "Иванов Иван"

    # A name from the callback skips CTS; a failing lookup never blocks the event,
    # and the speaker's known name is kept.
    assert (await template.on_message(request_for(world, "с именем", metadata={"sender_name": "Пётр"}))) is None
    assert len(looked) == 1

    class BrokenCTS(FakeCTS):
        async def find_user_by_huid(self, huid):
            raise botx_client.BotXConnectionError("CTS is down")

    monkeypatch.setattr(botx_client, "BotXClient", BrokenCTS)
    assert (await template.on_message(request_for(world, "ещё раз"))) is None
    async with world.sessions() as session:
        events = await fetch(session, AgentEvent)
        assert [e.payload["sender_name"] for e in events] == ["Иванов Иван", "Пётр", "Пётр"]


@pytest.mark.parametrize("override", [None, "true", "false"])
async def test_a2a_transport_uses_connection_tls_settings(monkeypatch, override):
    monkeypatch.delenv("GATEWAY_EXTERNAL_VERIFY_TLS", raising=False)
    if override is not None:
        monkeypatch.setenv("GATEWAY_EXTERNAL_VERIFY_TLS", override)
    # BotX verification is unrelated: disabling it must not weaken A2A.
    monkeypatch.setattr(integrations, "settings", type(main.settings)(_env_file=None, botx_verify_tls=False))
    seen = {}

    def respond(request):
        if request.method == "POST":
            return httpx.Response(202, json={"task_id": json.loads(request.content)["task_id"]})
        return httpx.Response(200, json={"task_id": "task-1", "conversation_id": "conv-1", "status": "queued"})

    http_client = httpx.AsyncClient
    seen = {}

    def capture_client(**kwargs):
        seen.update(kwargs)
        return http_client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(http_clients, "get_client", capture_client)
    for verify in (False, True):
        system = ExternalSystem(
            1, "Portal", "https://portal.test/api/v1/a2a/tasks", "bearer", "secret", verify_tls=verify,
        )
        client = agents.A2AClient(system)
        effective = verify and override != "false"
        assert await client.submit({"task_id": "task-1"}) == "task-1"
        assert seen["verify"] is effective and seen["trust_env"] is False
        assert await client.poll("task-1", "conv-1") is None
        assert seen["verify"] is effective and seen["trust_env"] is False


async def test_a2a_logs_statuses_and_transport_failures_without_secrets(monkeypatch, caplog):
    token = "private-a2a-token"
    url = "https://portal.test/api/v1/a2a/tasks"
    bad_response = f"<html>{'x' * 70_000} Portal frontend {token}</html>"
    responses = iter([
        httpx.Response(202, json={"task_id": "task-1"}),
        httpx.Response(200, json={"task_id": "task-1", "conversation_id": "conv-1", "status": "queued"}),
        httpx.Response(200, html=bad_response, headers={"X-Response-Id": "proxy-response"}),
        httpx.ConnectTimeout("connection timed out"),
    ])

    def respond(request):
        assert request.headers["Authorization"] == f"Bearer {token}"
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    http_client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: http_client(transport=transport, **kwargs))
    client = agents.A2AClient(ExternalSystem(1, "Portal", url, "bearer", token))
    payload = {"task_id": "task-1", "data": {"text": "диагностика"}}
    caplog.set_level(logging.DEBUG, logger=agents.logger.name)

    assert await client.submit(payload) == "task-1"
    assert await client.poll("task-1", "conv-1") is None
    with pytest.raises(agents.TaskSubmissionRejected):
        await client.submit(payload)
    with pytest.raises(httpx.ConnectTimeout):
        await client.poll("task-1", "conv-1")

    messages = [record.message for record in caplog.records if record.name == agents.logger.name]
    assert f"A2A request POST {url} task_id='task-1'" in messages
    assert any(f"POST {url} task_id='task-1' status=202 content_type='application/json'" in msg for msg in messages)
    assert any(f"GET {url}/task-1 task_id='task-1' status=200" in msg for msg in messages)
    assert any(msg.startswith("A2A HTTP response") and "bytes=" in msg for msg in messages)
    assert any(msg.startswith("A2A HTTP request") and "bytes=" in msg for msg in messages)
    assert any("error=ConnectTimeout" in msg for msg in messages)
    assert token not in caplog.text
    assert "диагностика" not in caplog.text
    assert "Portal frontend" not in caplog.text


async def test_admin_prompt_history_loads_revision_text_on_demand(world):
    async with admin_client() as admin:
        url = f"/api/v1/admin/agents/{world.agent_id}/revisions"
        entries = (await admin.get(url)).raise_for_status().json()["entries"]
        assert len(entries) == 1 and entries[0]["revision"] == 1 and "prompt" not in entries[0]
        saved = (await admin.get(f"{url}/1")).raise_for_status().json()
        current = (await admin.get(f"/api/v1/admin/agents/{world.agent_id}")).raise_for_status().json()
        assert saved == {"revision": 1, "prompt": current["prompt"]}
        assert (await admin.get(f"{url}/999")).status_code == 404


@pytest.mark.parametrize("template_id", ["change-management", "example"])
async def test_external_work_scopes_a2a_credentials_and_blocks_queued_retry_after_close(
    world, monkeypatch, template_id,
):
    class WorkCTS(FakeCTS):
        async def find_user_by_email(self, mail):
            return {"user_huid": world.user_a if mail.startswith("admin") else world.user_b}

        async def create_chat(self, name, chat_type, members):
            assert len(members) == 2
            return world.chat_a

        async def add_chat_admins(self, chat_id, user_huids):
            assert [str(user) for user in user_huids] == [world.user_a]

    monkeypatch.setattr(botx_client, "BotXClient", WorkCTS)
    monkeypatch.setattr(main.settings, "secret_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(main.settings, "botx_verify_tls", True)
    api_key = "ntf_work-test"
    async with world.sessions.begin() as session:
        internal = await session.get(InternalBot, world.internal.id)
        internal.template_id = template_id
        system = await session.get(NotificationIntegration, world.system_id)
        system.protocol = "a2a"
        session.add(NotificationRoute(integration_id=system.id, bot_id=world.bot_id, chat_ids=[]))
        await session.flush()
        session.add(NotificationToken(
            integration_id=system.id, bot_id=world.bot_id, digest=main.notification_token_digest(api_key),
            prefix="ntf_work",
        ))

    world.internal.template_id = template_id
    raw_token = "temporary-work-token"
    body = {
        "launch_key": "launch-1", "external_id": "CHG-42", "chat_name": "Работы CHG-42",
        "users": [{"mail": "admin@example.org", "role": "admin"}, {"mail": "member@example.org"}],
        "credentials": [{
            "source_slug": "external-system", "auth_type": "bearer", "payload": {"token": raw_token},
        }],
    }
    endpoint = "/api/v1/work-requests"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test",
        headers={"X-API-Key": api_key},
    ) as client:
        invalid = await client.post(endpoint, json={**body, "credentials": raw_token})
        assert invalid.status_code == 422 and raw_token not in invalid.text
        response = await client.post(endpoint, json=body)
        assert response.status_code == 202, response.text
        created = response.json()
        assert created["status"] == "pending" and created["chat_id"] is None
        assert (await client.post(endpoint, json=body)).json() == created
        assert (await client.post(endpoint, json={**body, "external_id": "CHG-43"})).status_code == 409

        async with world.sessions() as session:
            job = await one(session, Job)
            assert raw_token not in json.dumps(job.payload) and "credentials" not in job.payload["request"]

        worker = asyncio.create_task(jobs.process_jobs(world.botx, world.sessions))
        try:
            async with asyncio.timeout(5):
                while True:
                    status = (await client.get(f"{endpoint}/{created['request_id']}")).raise_for_status().json()
                    if status["status"] != "pending":
                        break
                    await asyncio.sleep(0)
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        assert status["status"] == "active" and status["chat_id"] == str(world.chat_a)

        async def command_from(user, text):
            return await dispatch.dispatch_queued_message(world.internal, world.bot_id, world.chat_a, {
                "kind": "message", "is_group": True, "sender_id": user,
                "message_id": str(uuid4()), "text": text, "command": text.split()[0],
            })

        assert "нет права" in await command_from(world.user_b, "/work Измени заявку")
        assert await command_from(world.user_a, "/work Проверь заявку") == ""
        llm = ScriptedLLM(
            {"task": {"text": "Проверь заявку"}},
            {"task": {"text": "Измени заявку"}},
        )
        await process(world, llm, world.botx)
        first = world.portal.requests[0]
        assert llm.envelope(0)["work"] == {"external_id": "CHG-42", "status": "active"}
        assert first["data"]["referenced_context"]["external_id"] == "CHG-42"
        assert world.portal.run_credentials[0]["credentials"][0]["payload"] == {"token": raw_token}
        assert raw_token not in json.dumps(first)

        assert await command_from(world.user_a, "/work Измени заявку") == ""
        world.portal.scripted = [httpx.Response(503)]
        await process(world, llm, world.botx)
        assert len(world.portal.requests) == 2
        assert "только уполномоченный" in await command_from(world.user_b, "/close")
        assert await command_from(world.user_a, "/close") == "Работы закрыты."
        assert (await client.get(f"{endpoint}/{created['request_id']}")).json()["status"] == "closed"

        await make_actions_due(world)
        await deliver_all(world, world.botx)
        assert len(world.portal.requests) == 2
        async with world.sessions() as session:
            task = await one(session, AgentTask, AgentTask.task_id == world.portal.requests[-1]["task_id"])
            assert task.work_request_id == UUID(created["request_id"])
            assert task.status == "delivery_failed"
            work = await session.scalar(select(WorkRequest.credentials))
            assert work.startswith("fernet:") and raw_token not in work


async def test_botx_ack_requires_committed_job_and_failed_command_can_retry(world, monkeypatch):
    import gateway.backend.bot as bot_module

    async with world.sessions.begin() as session:
        account = await session.get(Bot, world.bot_id)
        session.add(UserGrant(internal_bot_id=world.internal.id, user_id=world.user_a, permission="use"))
    monkeypatch.setattr(account_provider, "_accounts", {})
    account_provider.upsert(bot_account(account))
    proof = build_botx_jwt_v2(bot_id=account.id, bot_host="cts.test", secret_key=account.secret_key)
    raw = {
        "bot_id": str(world.bot_id), "sync_id": str(uuid4()), "proto_version": 4, "source_sync_id": None,
        "command": {"body": "hello", "command_type": "user", "data": {}, "metadata": {}},
        "from": {"host": "cts.test", "user_huid": world.user_a, "group_chat_id": str(world.chat_a),
                 "chat_type": "chat"},
        "entities": [], "attachments": [],
    }
    isolated_bot = make_bot()
    monkeypatch.setattr(inbound, "bot", isolated_bot)
    record_chat = bot_module.record_chat
    entered, release = asyncio.Event(), asyncio.Event()

    async def fail_once(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await release.wait()
            raise RuntimeError("simulated database write failure")
        return await record_chat(*args, **kwargs)

    monkeypatch.setattr(bot_module, "record_chat", fail_once)
    headers = {"Authorization": f"Bearer {proof}"}
    try:
        async with admin_client() as client, asyncio.timeout(5):
            assert (await client.post("/command", json=raw)).status_code == 401
            first = asyncio.create_task(client.post("/command", json=raw, headers=headers))
            try:
                await entered.wait()
                assert not first.done()
            finally:
                release.set()
            assert (await first).status_code == 503
            async with world.sessions() as session:
                assert not await fetch(session, Job)
                assert not await fetch(session, InboundEvent)
            assert (await client.post("/command", json=raw, headers=headers)).status_code == 202
            async with world.sessions() as session:
                assert (await one(session, Job)).payload["message_id"] == raw["sync_id"]
                assert (await one(session, InboundEvent)).message_id == raw["sync_id"]
            assert (await client.post("/command", json=raw, headers=headers)).status_code == 202
            async with world.sessions() as session:
                assert len(await fetch(session, Job)) == 1
    finally:
        await isolated_bot.shutdown()


async def test_rebinding_used_dialog_routes_to_new_agent_and_fences_previous_work(world):
    await message(world, world.chat_a, "старый текст")
    await process(world, ScriptedLLM({"message": "старый ответ", "task": {"text": "старое поручение"}}))
    await message(world, world.chat_a, "старый запрос в очереди")
    async with world.sessions.begin() as session:
        new = Agent(name="Новый агент", prompt="Новый системный промпт.", prompt_revision=1)
        session.add(new)
        await session.flush()
        session.add(AgentPromptRevision(agent_id=new.id, revision=1, prompt=new.prompt))
    async with admin_client() as client:
        response = await client.put(f"/api/v1/admin/internal-bots/{world.internal.id}", json={
            "name": world.internal.name, "template_id": "echo", "agent_id": new.id,
        })
        assert response.status_code == 200, response.text

    # Work already queued by the old agent must be skipped even before the first new message.
    await deliver_all(world, world.botx)
    assert not world.botx.sent and not world.portal.requests
    assert await dispatch.dispatch_queued_message(world.internal, world.bot_id, world.chat_a, {
        "kind": "message", "text": "новый вопрос", "sender_id": world.user_a,
        "message_id": str(uuid4()),
    }) == ""
    llm = ScriptedLLM({"message": "новый ответ"})
    await process(world, llm, world.botx, passes=2)
    assert llm.system_prompt(0).startswith(new.prompt)
    assert llm.transcript(0) == [] and llm.envelope(0)["tasks"] == []
    assert [sent.body for sent in world.botx.sent] == ["новый ответ"]
    async with world.sessions() as session:
        assert (await one(session, AgentConversation)).agent_id == new.id
        assert (await one(session, AgentTask)).status == "cancelled"


async def test_clear_fences_a_running_pass_and_preexisting_queue(world):
    await message(world, world.chat_a, "первый вопрос")
    await process(world, ScriptedLLM({"message": "старый ответ в очереди"}))
    await message(world, world.chat_a, "вопрос, который уже читает LLM")
    entered, resume = asyncio.Event(), asyncio.Event()

    class InFlightLLM(ScriptedLLM):
        async def structured(self, *args, **kwargs):
            entered.set()
            await resume.wait()
            return await super().structured(*args, **kwargs)

    llm = InFlightLLM({"message": "ответ после очистки", "next_wake_at": in_an_hour(),
                       "task": {"text": "устаревшее поручение"}})
    async with asyncio.timeout(5):
        running = asyncio.create_task(agents.process_next_event(world.sessions, llm))
        try:
            await entered.wait()
            await message(world, world.chat_a, "старое событие в очереди")
            clear_id = str(uuid4())
            async with world.sessions.begin() as session:
                session.add(InboundEvent(bot_id=world.bot_id, chat_id=world.chat_a, message_id=clear_id, payload={}))
            assert "очищена" in await clear_chat_history(HandlerRequest(
                str(world.bot_id), str(world.chat_a), "personal", world.user_a, clear_id, "/clear",
            ))
        finally:
            resume.set()
            await running

    await deliver_all(world, world.botx)
    assert await agents.process_next_event(world.sessions, ScriptedLLM())
    async with world.sessions() as session:
        assert not await fetch(session, AgentMessage)
        assert not await fetch(session, AgentTask)
        assert not await fetch(session, AgentEvent, AgentEvent.kind == "timer")
        assert (await one(session, AgentConversation)).next_wake_at is None
        assert (await one(session, AgentAction)).status == "skipped"
    assert not world.botx.sent


async def test_template_reply_with_lost_botx_callback_is_parked(world, monkeypatch):
    calls = []

    async def send_message(**kwargs):
        calls.append(kwargs)
        raise CallbackNotReceivedError(uuid4())

    monkeypatch.setattr(world.botx, "send_message", send_message)
    async with world.sessions.begin() as session:
        session.add(Job(bot_id=world.bot_id, chat_id=world.chat_a, payload={
            "kind": "message", "text": "/help", "command": "/help", "sender_id": world.user_a,
            "message_id": str(uuid4()),
        }))
    task = asyncio.create_task(jobs.process_jobs(world.botx, world.sessions))
    try:
        async with asyncio.timeout(5):
            while True:
                async with world.sessions() as session:
                    job = await one(session, Job)
                    if job.status in {"failed", "uncertain", "completed"}:
                        break
                await asyncio.sleep(0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert job.status == "uncertain" and len(calls) == job.attempts == 1


async def test_restart_after_send_before_receipt_never_dispatches_same_notification(world, monkeypatch):
    calls = []

    async def send(*args):
        calls.append(args)

    async def stop_before_receipt(*args):
        raise asyncio.CancelledError

    monkeypatch.setattr(jobs, "deliver_notification", send)
    monkeypatch.setattr(jobs, "_mark_delivered", stop_before_receipt)
    async with world.sessions.begin() as session:
        session.add(Job(bot_id=world.bot_id, chat_id=world.chat_a, payload={
            "kind": "notification", "text": "one notification",
        }))
    with pytest.raises(asyncio.CancelledError):
        await jobs.process_jobs(world.botx, world.sessions)

    async def resume_and_check(_):
        assert await jobs._claim(world.sessions) is None

    monkeypatch.setattr(worker, "process_jobs", resume_and_check)
    await worker._recover_jobs_and_process(world.botx)
    async with world.sessions() as session:
        job = await one(session, Job)
        assert job.status == "uncertain" and job.payload["delivery_error"] == "worker_restarted_during_delivery"
    assert len(calls) == job.attempts == 1


async def test_recovered_job_rejects_preceding_workers_claim(world, monkeypatch):
    async with world.sessions.begin() as session:
        session.add(Job(bot_id=world.bot_id, chat_id=world.chat_a, payload={
            "kind": "notification", "text": "queued notification",
        }))
    first = await jobs._claim(world.sessions)

    async def pause_recovered_worker(_):
        pass

    monkeypatch.setattr(worker, "process_jobs", pause_recovered_worker)
    await worker._recover_jobs_and_process(world.botx)
    second = await jobs._claim(world.sessions)
    assert first.job_id == second.job_id and second.attempts == first.attempts + 1

    with pytest.raises(RuntimeError, match="Lost job claim"):
        await jobs._start_effect(world.sessions, first)
    async with world.sessions() as session:
        await jobs._persist(session, first, jobs.JobOutcome("failed"))
    await jobs._start_effect(world.sessions, second)
    async with world.sessions() as session:
        job = await one(session, Job)
        assert job.status == "processing" and job.payload["effect_started"] is True


@pytest.mark.parametrize("create_uncertain", [False, True])
async def test_work_request_retries_before_creation_and_records_its_outcome(world, monkeypatch, create_uncertain):
    chat_id = uuid4()
    calls = []

    class CTS:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def find_user_by_email(self, mail):
            calls.append("lookup")
            if calls.count("lookup") == 1:
                raise botx_client.BotXTimeoutError("lookup timeout") from httpx.ReadTimeout("lookup timeout")
            return {"user_huid": world.user_a}

        async def create_chat(self, name, chat_type, members):
            calls.append("create")
            if create_uncertain:
                raise botx_client.BotXTimeoutError("create timeout") from httpx.ReadTimeout("create timeout")
            return chat_id

        async def add_chat_admins(self, current_chat, members):
            assert current_chat == chat_id
            calls.append("admins")
            if calls.count("admins") == 1:
                raise botx_client.BotXTimeoutError("admins timeout") from httpx.ReadTimeout("admins timeout")

    monkeypatch.setattr(botx_client, "BotXClient", CTS)
    async with world.sessions.begin() as session:
        work = WorkRequest(integration_id=world.system_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
                           launch_key="test", external_id="test", a2a_system_id=world.system_id,
                           a2a_url="https://portal.test", parameters={}, credentials="test")
        session.add(work)
        await session.flush()
        session.add(Job(bot_id=world.bot_id, chat_id=work.id, payload={
            "kind": "create_chat", "request": {"chat_name": "Work", "users": [
                {"mail": "user@example.test", "role": "admin"},
            ]},
            "bot_id": str(world.bot_id), "work_request_id": str(work.id),
        }))

    task = asyncio.create_task(jobs.process_jobs(world.botx, world.sessions))
    try:
        async with asyncio.timeout(5):
            retry_checkpoints = [(1, None)] if create_uncertain else [(1, None), (2, chat_id)]
            for attempts, expected_chat in retry_checkpoints:
                while True:
                    async with world.sessions.begin() as session:
                        job = await one(session, Job)
                        if job.attempts == attempts and job.status == "pending":
                            current = await session.get(WorkRequest, work.id)
                            assert current.status == "pending" and current.chat_id == expected_chat
                            assert job.retry_at is not None
                            job.retry_at = None
                            break
                    await asyncio.sleep(0)
            while True:
                async with world.sessions() as session:
                    expected_job_status = "uncertain" if create_uncertain else "completed"
                    if (await one(session, Job)).status == expected_job_status:
                        current = await session.get(WorkRequest, work.id)
                        if create_uncertain:
                            assert current.status == "uncertain" and current.chat_id is None and current.error == "timeout"
                        else:
                            assert current.status == "active" and current.chat_id == chat_id
                        break
                await asyncio.sleep(0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    expected_calls = ["lookup", "lookup", "create"]
    if not create_uncertain:
        expected_calls.extend(["admins", "admins"])
    assert calls == expected_calls


async def test_a2a_question_accepts_reply_when_only_delivery_callback_is_lost(world, monkeypatch):
    await enable_confirmations(world)
    _, task = await delegate(world)
    await deliver_all(world, world.botx)
    pause_id = uuid4()
    awaiting_callback, release = asyncio.Event(), asyncio.Event()

    async def lost_callback(sync_id):
        awaiting_callback.set()
        await release.wait()
        raise CallbackNotReceivedError(sync_id)

    monkeypatch.setattr(world.botx, "wait_botx_method_callback", lost_callback)
    async with asyncio.timeout(5):
        polling = asyncio.create_task(poll_confirmation(world, task, pause_id))
        try:
            await awaiting_callback.wait()
            question = world.botx.sent[-1]
            assert await confirmation_reply(world, question.message_id) == ""
            async with world.sessions() as session:
                assert (await one(session, AgentAction, AgentAction.kind == "confirm_response")).status == "pending"
        finally:
            release.set()
            await polling
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "confirm_question")
        assert action.status == "uncertain" and action.delivered_message_id == question.message_id
        assert (await one(session, AgentConfirmation)).question_message_id == question.message_id
    assert len(world.portal.response_requests) == 1
    assert world.portal.response_requests[0]["value"] is True


async def test_a2a_question_marks_uncertain_when_callback_alarm_is_gone(world, monkeypatch):
    await enable_confirmations(world)
    _, task = await delegate(world)
    await deliver_all(world, world.botx)
    pause_id = uuid4()

    async def missing_callback(sync_id):
        raise BotXMethodCallbackNotFoundError(sync_id)

    monkeypatch.setattr(world.botx, "wait_botx_method_callback", missing_callback)
    await poll_confirmation(world, task, pause_id)
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "confirm_question")
        pause = await one(session, AgentConfirmation)
        assert action.status == "uncertain" and action.last_error == "timeout"
        assert action.delivered_message_id == pause.question_message_id
    question = world.botx.sent[-1]
    assert await confirmation_reply(world, question.message_id) == ""


async def test_a2a_failed_delivery_callback_closes_the_open_pause(world, monkeypatch):
    await enable_confirmations(world)
    _, task = await delegate(world)
    await deliver_all(world, world.botx)
    pause_id = uuid4()
    failed = BotAPIMethodFailedCallback(
        sync_id=uuid4(), status="error", reason="internal", errors=[], error_data={},
    )

    async def failed_callback(sync_id):
        return failed

    monkeypatch.setattr(world.botx, "wait_botx_method_callback", failed_callback)
    await poll_confirmation(world, task, pause_id)
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "confirm_question")
        pause = await one(session, AgentConfirmation)
        assert action.status == "failed" and action.delivered_message_id == pause.question_message_id
        assert pause.closed_at is not None and pause.question_message_id is not None
    question = world.botx.sent[-1]
    assert await confirmation_reply(world, question.message_id) == "Это подтверждение уже закрыто."
    assert world.portal.response_requests == []


async def test_a2a_poll_reenters_queue_behind_already_due_reply(world, monkeypatch):
    await delegate(world)
    await deliver_all(world, world.botx)
    await message(world, world.chat_a, "ещё вопрос")
    await process(world, ScriptedLLM({"message": "готовый ответ"}))
    await make_actions_due(world)
    now = datetime.now(UTC)
    monkeypatch.setattr(agent_delivery, "_now", lambda: now)
    assert await agents.deliver_next_action(world.sessions, world.botx)
    assert len(world.portal.polls) == 1
    now += timedelta(seconds=main.settings.agent_task_poll_seconds + 1)
    assert await agents.deliver_next_action(world.sessions, world.botx)
    assert len(world.portal.polls) == 1 and world.botx.sent[-1].body == "готовый ответ"


async def test_live_llm_pass_renews_lease_past_reaper_cutoff(world, monkeypatch):
    now = datetime.now(UTC)
    monkeypatch.setattr(agent_events, "_now", lambda: now)
    monkeypatch.setattr(agent_locks, "_now", lambda: now)
    await message(world, world.chat_a, "долгий ответ")
    enter_model, resume = asyncio.Event(), asyncio.Event()

    class InFlightLLM(ScriptedLLM):
        async def structured(self, *args, **kwargs):
            enter_model.set()
            await resume.wait()
            return await super().structured(*args, **kwargs)

    llm = InFlightLLM({"message": "ответ после продления"})
    async with asyncio.timeout(5):
        running = asyncio.create_task(agents.process_next_event(world.sessions, llm))
        try:
            await enter_model.wait()
            now += timedelta(seconds=main.settings.agent_lock_stale_seconds + 1)
            while True:
                async with world.sessions() as session:
                    row = await one(session, AgentEvent)
                    if aware(row.locked_at) == now:
                        token = row.lock_token
                        break
                await asyncio.sleep(0)
            await agents.release_stale_locks(world.sessions)
            async with world.sessions() as session:
                row = await one(session, AgentEvent)
                assert row.status == "processing" and row.lock_token == token
        finally:
            resume.set()
            assert await running
    async with world.sessions() as session:
        row = await one(session, AgentEvent)
        assert row.status == "done" and row.attempts == 1


async def test_message_wake_uses_its_own_reply_target_and_preceding_context(world):
    first, second = uuid4(), uuid4()
    await message(world, world.chat_a, "first message", user=world.user_a, message_id=first)
    await message(world, world.chat_a, "later message", user=world.user_b, message_id=second)
    llm = ScriptedLLM({"message": "reply one"}, {"message": "reply two"})
    await process(world, llm, world.botx, passes=2)
    assert [sent.sync_id for sent in world.botx.sent] == [first, second]
    assert llm.transcript(0) == []
    assert llm.transcript(1) == [("user", "first message"), ("assistant", "reply one")]


async def test_timer_keeps_initiator_after_another_user_writes(world):
    first = uuid4()
    await message(world, world.chat_a, "set timer", user=world.user_a, message_id=first)
    await process(world, ScriptedLLM({"next_wake_at": in_an_hour()}))
    await message(world, world.chat_a, "another user", user=world.user_b)
    await fire_timers(world)
    llm = ScriptedLLM({"task": {"text": "timer follow-up"}})
    await process(world, llm)
    assert llm.envelope(0)["wake"]["kind"] == "timer"
    async with world.sessions() as session:
        task = await one(session, AgentTask)
        assert task.initiator_huid == world.user_a and task.reply_to_message_id == first


async def test_same_group_chat_can_be_seen_on_replacement_botx(world):
    await message(world, world.chat_a, "old transport")
    new_bot = uuid4()
    async with world.sessions.begin() as session:
        session.add(Bot(id=new_bot, name="replacement"))
        await session.flush()
        internal = await session.get(InternalBot, world.internal.id)
        internal.botx_id = new_bot
    assert await agents.record_message_event(
        world.sessions, agent_id=world.agent_id, internal_bot_id=world.internal.id,
        bot_id=new_bot, chat_id=world.chat_a, chat_type="group", user_id=world.user_b,
        message_id=str(uuid4()), text="new transport",
    )
    llm = ScriptedLLM({"message": "new reply"})
    await process(world, llm, world.botx, passes=2)
    assert llm.transcript(0) == []
    assert len(world.botx.sent) == 1 and world.botx.sent[0].bot_id == new_bot


async def test_unknown_llm_decision_fields_fail_the_pass(world):
    await message(world, world.chat_a, "request")
    await process(world, ScriptedLLM({"tasks": [{"text": "example"}]}, {"tasks": []}, {"tasks": []}))
    async with world.sessions() as session:
        assert (await one(session, AgentEvent)).status == "failed"
        assert not await fetch(session, AgentAction)


async def test_a2a_result_respects_bot_scope(world):
    _, task = await delegate(world)
    body = a2a.A2AResult(task_id=task.task_id, conversation_id=task.conversation_id,
                         event_id="scope-test", status="succeeded", result={"text": "done"})
    async with world.sessions.begin() as session:
        with pytest.raises(HTTPException) as denied:
            await agents.accept_result(session, world.system_id, body, bot_scope=uuid4())
        assert denied.value.status_code == 404
        assert not await fetch(session, AgentResult)
        await agents.accept_result(session, world.system_id, body, bot_scope=world.bot_id)
    async with world.sessions() as session:
        assert (await one(session, AgentResult)).event_id == "scope-test"


async def test_assignment_result_respects_bot_scope(world):
    async with world.sessions.begin() as session:
        run = KopatychRun(
            run_id=uuid4(), bot_id=world.bot_id, internal_bot_id=world.internal.id, delivery_mode="push",
            external_system_id=world.system_id, chat_id=world.chat_a, sender_id=world.user_a,
            source_message_id=uuid4(), portal_url="https://portal.test",
        )
        session.add(run)
    callback = AssignmentCallback(
        run_id=run.run_id, event_id=uuid4(), sequence=1, kind="final", status="completed",
        result={"text": "done"},
    )
    async with world.sessions.begin() as session:
        with pytest.raises(HTTPException) as denied:
            await assignment_delivery.enqueue_assignment_event(session, world.system_id, callback, bot_scope=uuid4())
        assert denied.value.status_code == 404
        assert not await fetch(session, Job)
        await assignment_delivery.enqueue_assignment_event(session, world.system_id, callback, bot_scope=world.bot_id)
    async with world.sessions() as session:
        assert (await one(session, Job)).bot_id == world.bot_id


@pytest.mark.parametrize("interrupted", [False, True])
async def test_kopatych_poll_parks_delivery_when_ack_is_lost(world, monkeypatch, interrupted):
    portal_event = PortalEvent(event_id=uuid4(), sequence=1, kind="completed", payload={"content": "one result"})
    sent = []

    async def events(run):
        assert run.cursor == 0
        return [portal_event]

    async def reply_message(**kwargs):
        sent.append(kwargs)
        if interrupted:
            raise asyncio.CancelledError
        raise CallbackNotReceivedError(uuid4())

    monkeypatch.setattr(assignment_polling, "_portal", lambda *args, **kwargs: SimpleNamespace(events=events))
    async with world.sessions.begin() as session:
        run = KopatychRun(
            run_id=uuid4(), bot_id=world.bot_id, internal_bot_id=world.internal.id,
            external_system_id=world.system_id, chat_id=world.chat_a, sender_id=world.user_a,
            source_message_id=uuid4(), portal_url="https://portal.test",
        )
        session.add(run)
    bot_client = SimpleNamespace(reply_message=reply_message)
    failure = asyncio.CancelledError if interrupted else CallbackNotReceivedError
    with pytest.raises(failure):
        await assignment_polling._poll_run(world.sessions, bot_client, run.request_id)
    await assignment_polling._poll_run(world.sessions, bot_client, run.request_id)
    async with world.sessions() as session:
        assert (await one(session, Job)).status == "uncertain"
        assert (await one(session, KopatychRun)).status == "delivery_uncertain"
    assert len(sent) == 1


async def test_model_pass_deadline_unblocks_the_next_dialog(world):
    class SlowLLM(ScriptedLLM):
        timeout = 0.05

        async def structured(self, *args, **kwargs):
            await asyncio.Event().wait()

    await message(world, world.chat_a, "slow")
    await message(world, world.chat_b, "ready", user=world.user_b)
    async with asyncio.timeout(3):
        assert await agents.process_next_event(world.sessions, SlowLLM())
        await process(world, ScriptedLLM({"message": "next dialog works"}), world.botx)
    async with world.sessions() as session:
        rows = await fetch(session, AgentEvent)
        assert [row.status for row in rows] == ["failed", "done"]
        assert rows[0].error == f"Agent pass deadline exceeded [{LLMErrorCode.TIMEOUT}]"
    assert [sent.body for sent in world.botx.sent] == ["next dialog works"]


@pytest.mark.parametrize("marker", ["effect_started", "delivered_message_id"])
async def test_worker_restart_cascades_uncertain_to_work_request(world, monkeypatch, marker):
    """Recovery parks a create_chat job and marks its WorkRequest uncertain."""
    async with world.sessions.begin() as session:
        work = WorkRequest(integration_id=world.system_id, internal_bot_id=world.internal.id, bot_id=world.bot_id,
                           launch_key=f"recovery-{marker}", external_id="recovery", a2a_system_id=world.system_id,
                           a2a_url="https://portal.test", parameters={}, credentials="test")
        session.add(work)
        await session.flush()
        payload = {"kind": "create_chat", "request": {"chat_name": "Work", "users": []},
                   "bot_id": str(world.bot_id), "work_request_id": str(work.id)}
        payload[marker] = str(uuid4()) if marker == "delivered_message_id" else True
        session.add(Job(bot_id=world.bot_id, chat_id=uuid4(), payload=payload, status="processing", attempts=1))

    async def pause(_):
        pass

    monkeypatch.setattr(worker, "process_jobs", pause)
    await worker._recover_jobs_and_process(world.botx)
    async with world.sessions() as session:
        job = await one(session, Job)
        assert job.status == "uncertain"
        expected = ("worker_restarted_after_delivery" if marker == "delivered_message_id"
                    else "worker_restarted_during_delivery")
        assert job.payload["delivery_error"] == expected
        assert job.payload.get("effect_started") is None  # stripped by terminal_job_payload
        work = await one(session, WorkRequest)
        assert work.status == "uncertain" and work.error == expected


async def test_supervised_worker_restarts_then_recovers(world, monkeypatch):
    name = "qa-supervisor"
    n = {"value": 0}

    class W(worker.SupervisedWorker):
        failed_after_restarts = 10

        async def work(self):
            n["value"] += 1
            if n["value"] < 3:
                raise RuntimeError("crash")
            # The first successful run resets the failure gauge; the next
            # iteration ends the supervised loop deterministically so the test
            # cannot leave a never-ending worker task behind.
            if n["value"] == 4:
                raise asyncio.CancelledError

    W.name = name
    before_restarts = REGISTRY.get_sample_value("gateway_worker_restarts_total", {"worker": name}) or 0
    w = W()
    task = asyncio.create_task(w.run())
    try:
        async with asyncio.timeout(5):
            while not task.done():
                await asyncio.sleep(0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert n["value"] == 4
    assert REGISTRY.get_sample_value("gateway_worker_restarts_total", {"worker": name}) == before_restarts + 2
    # A successful run resets the failure gauge.
    assert REGISTRY.get_sample_value("gateway_worker_failed", {"worker": name}) == 0


async def test_supervised_worker_sets_failed_gauge_after_threshold(world, monkeypatch):
    name = "qa-supervisor-fail"
    n = {"value": 0}

    class W(worker.SupervisedWorker):
        failed_after_restarts = 2

        async def work(self):
            if n["value"] >= 3:
                raise asyncio.CancelledError
            n["value"] += 1
            raise RuntimeError("always crashes")

    W.name = name
    w = W()
    task = asyncio.create_task(w.run())
    try:
        async with asyncio.timeout(5):
            while REGISTRY.get_sample_value("gateway_worker_failed", {"worker": name}) != 1:
                await asyncio.sleep(0)
            while not task.done():
                await asyncio.sleep(0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert REGISTRY.get_sample_value("gateway_worker_failed", {"worker": name}) == 1
    assert n["value"] == 3


async def test_supervise_loop_restarts_a_crashed_component(world, monkeypatch):
    name = "qa-loop"
    calls = {"n": 0}

    async def factory():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("crash")

    before = REGISTRY.get_sample_value("gateway_worker_restarts_total", {"worker": name}) or 0
    await worker._supervise_loop(name, factory)
    assert calls["n"] == 2
    assert REGISTRY.get_sample_value("gateway_worker_restarts_total", {"worker": name}) == before + 1


async def test_singleton_job_worker_runs_directly_outside_postgres(world, monkeypatch):
    calls = {"n": 0}

    class StubWorker:
        async def run(self):
            calls["n"] += 1

    monkeypatch.setattr(worker.db, "engine", SimpleNamespace(dialect=SimpleNamespace(name="sqlite")))
    w = worker.SingleInstanceJobWorker(world.botx)
    w.worker = StubWorker()
    await w.work()
    assert calls["n"] == 1


async def test_a2a_question_rejected_send_is_rescheduled(world, monkeypatch):
    await enable_confirmations(world)
    _, task = await delegate(world)
    await deliver_all(world, world.botx)
    pause_id = uuid4()
    response = httpx.Response(422, text="Rejected", request=httpx.Request("POST", "https://cts.test/notify"))

    async def reject(*args, **kwargs):
        raise InvalidBotXStatusCodeError(response)

    monkeypatch.setattr(world.botx, "send_message", reject)
    await poll_confirmation(world, task, pause_id)
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "confirm_question")
        assert action.status == "pending" and action.attempts == 1
        assert "InvalidBotXStatusCodeError" in action.last_error


async def test_a2a_question_connect_error_is_rescheduled(world, monkeypatch):
    await enable_confirmations(world)
    _, task = await delegate(world)
    await deliver_all(world, world.botx)
    pause_id = uuid4()

    async def conn_error(*args, **kwargs):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(world.botx, "send_message", conn_error)
    await poll_confirmation(world, task, pause_id)
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "confirm_question")
        assert action.status == "pending" and action.attempts == 1
        assert "ConnectError" in action.last_error


async def test_a2a_question_unclassified_send_failure_is_parked(world, monkeypatch):
    await enable_confirmations(world)
    _, task = await delegate(world)
    await deliver_all(world, world.botx)
    pause_id = uuid4()

    async def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(world.botx, "send_message", boom)
    await poll_confirmation(world, task, pause_id)
    async with world.sessions() as session:
        action = await one(session, AgentAction, AgentAction.kind == "confirm_question")
        assert action.status == "uncertain"
        assert "RuntimeError" in action.last_error


async def test_persist_failure_is_retried_three_times_then_succeeds(world, monkeypatch):
    async with world.sessions.begin() as session:
        session.add(Job(bot_id=world.bot_id, chat_id=world.chat_a, payload={
            "kind": "notification", "text": "persist me",
        }))
    monkeypatch.setattr(jobs, "deliver_notification", AsyncMock())
    calls = {"n": 0}
    real_persist = jobs._persist

    async def flaky_persist(session, execution, outcome):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("db write failed")
        await real_persist(session, execution, outcome)

    monkeypatch.setattr(jobs, "_persist", flaky_persist)
    task = asyncio.create_task(jobs.process_jobs(world.botx, world.sessions))
    try:
        async with asyncio.timeout(5):
            while True:
                async with world.sessions() as session:
                    job = await one(session, Job)
                    if job.status in {"completed", "failed", "uncertain"}:
                        break
                await asyncio.sleep(0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert calls["n"] == 3 and job.status == "completed"


async def test_persist_failure_raises_after_three_attempts(world, monkeypatch):
    async with world.sessions.begin() as session:
        session.add(Job(bot_id=world.bot_id, chat_id=world.chat_a, payload={
            "kind": "notification", "text": "persist me",
        }))
    monkeypatch.setattr(jobs, "deliver_notification", AsyncMock())

    async def always_fail(session, execution, outcome):
        raise RuntimeError("db down")

    monkeypatch.setattr(jobs, "_persist", always_fail)
    with pytest.raises(RuntimeError, match="db down"):
        await jobs.process_jobs(world.botx, world.sessions)


async def test_agent_worker_loop_survives_a_failed_step(world, monkeypatch):
    calls = {"n": 0}

    async def step():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        raise asyncio.CancelledError

    task = asyncio.create_task(agent_worker._loop(step, "qa-agent"))
    try:
        async with asyncio.timeout(5):
            while not task.done():
                await asyncio.sleep(0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    # The first failure is logged and the loop continues to the next step.
    assert calls["n"] == 2


async def test_run_agent_worker_cancels_cleanly_and_closes_registry(world, monkeypatch):
    monkeypatch.setattr(agent_worker, "release_stale_locks", AsyncMock(return_value=False))
    monkeypatch.setattr(agent_worker, "process_next_event", AsyncMock(return_value=False))
    monkeypatch.setattr(agent_worker, "deliver_next_action", AsyncMock(return_value=False))
    closed = []
    monkeypatch.setattr(agent_worker.LLMRegistry, "aclose", AsyncMock(side_effect=lambda: closed.append(True)))

    task = asyncio.create_task(agent_worker.run_agent_worker(world.sessions, world.botx))
    try:
        async with asyncio.timeout(5):
            # Give the TaskGroup a chance to spin the three loops.
            for _ in range(20):
                await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert closed == [True]
    assert agent_worker.release_stale_locks.await_count >= 1
    assert agent_worker.process_next_event.await_count >= 1
    assert agent_worker.deliver_next_action.await_count >= 1


async def test_supervise_loop_sets_failed_gauge_after_threshold(world, monkeypatch):
    name = "qa-loop-fail"
    n = {"value": 0}

    async def factory():
        n["value"] += 1
        raise RuntimeError("crash")

    task = asyncio.create_task(worker._supervise_loop(name, factory))
    try:
        async with asyncio.timeout(5):
            while (REGISTRY.get_sample_value("gateway_worker_failed", {"worker": name}) or 0) != 1:
                await asyncio.sleep(0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert n["value"] >= worker.SupervisedWorker.failed_after_restarts
    assert REGISTRY.get_sample_value("gateway_worker_failed", {"worker": name}) == 1


async def test_credential_sync_worker_reloads_accounts(world, monkeypatch):
    calls = {"loads": 0}
    replaced = []

    async def load(session):
        calls["loads"] += 1
        return ["account"]

    monkeypatch.setattr(worker, "load_accounts", load)
    monkeypatch.setattr(worker.account_provider, "replace_all", lambda accounts: replaced.append(accounts))
    task = asyncio.create_task(worker.CredentialSyncWorker().work())
    try:
        async with asyncio.timeout(5):
            while calls["loads"] < 2:
                await asyncio.sleep(0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert calls["loads"] >= 2 and replaced and replaced[-1] == ["account"]


async def test_recover_jobs_and_work_spawns_all_loops(world, monkeypatch):
    spawned = []

    async def fake_supervise(name, factory):
        spawned.append(name)

    monkeypatch.setattr(worker, "_supervise_loop", fake_supervise)
    await worker.recover_jobs_and_work(world.botx)
    assert spawned == ["jobs", "portal", "chat_reconcile", "agent", "retention"]


async def test_job_worker_delegates_to_recovery(world, monkeypatch):
    called = []

    async def rec(bot_client):
        called.append(bot_client)

    monkeypatch.setattr(worker, "recover_jobs_and_work", rec)
    await worker.JobWorker(world.botx).work()
    assert called == [world.botx]


async def test_backward_compatible_worker_entry_points(world, monkeypatch):
    ran = []

    class Stub:
        def __init__(self, bot_client):
            pass

        async def run(self):
            ran.append("run")

    monkeypatch.setattr(worker, "SingleInstanceJobWorker", Stub)
    await worker.job_worker(world.botx)
    assert ran == ["run"]

    class StubWorker(worker.JobWorker):
        async def run(self):
            ran.append("job")

    monkeypatch.setattr(worker, "JobWorker", StubWorker)
    await worker.supervise_worker(world.botx)
    assert ran == ["run", "job"]
