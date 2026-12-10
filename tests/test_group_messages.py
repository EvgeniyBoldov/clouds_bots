import asyncio
import uuid
from types import SimpleNamespace

import httpx
from pybotx.models.message.incoming_message import BotAPIIncomingMessage
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway.backend.integrations import HandlerRequest, HandlerResult
from gateway.bots.base import BaseBot, command
from gateway.runtime import dispatch
from scripts import botx_emulator


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


def test_group_history_and_routing(monkeypatch):
    from gateway import db
    from gateway.backend.bot import incoming_message
    from gateway.backend.models import (
        Base,
        Bot,
        Chat,
        InboundEvent,
        InternalBot,
        Job,
        Message,
        UserGrant,
    )

    async def exercise():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(db, "Session", sessions)
        bot_id, chat_id, huid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with sessions.begin() as session:
            session.add(Bot(id=bot_id, name="test", enabled=True))
            await session.flush()
            internal = InternalBot(botx_id=bot_id, name="test handler", template_id="echo")
            session.add(internal)
            session.add(Chat(
                bot_id=bot_id, chat_id=chat_id, chat_type="group",
                settings={"a2a_run_credentials": [{"payload": "internal"}], "general": "visible"},
            ))
        received = []
        reply_to = uuid.uuid4()

        async def receive(path, payload, sender_bot_id):
            assert path == "/command" and sender_bot_id == bot_id
            event = BotAPIIncomingMessage.model_validate(payload).to_domain(payload)
            received.append(event)
            await incoming_message(event, None)
            return 202, {"result": "accepted"}

        monkeypatch.setattr(botx_emulator, "post_gateway", receive)
        monkeypatch.setattr(botx_emulator, "chats", {})
        transport = httpx.ASGITransport(app=botx_emulator.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://emulator") as emulator:
            async def send(text, **entities):
                response = await emulator.post("/simulate/message", json={
                    "bot_id": str(bot_id), "chat_id": str(chat_id), "user_huid": str(huid),
                    "chat_type": "group", "text": text, **entities,
                })
                assert response.status_code == 202, response.text

            await send("ordinary", mention=False)
            await send("/ping", mention=False)
            await send("hello", mention=True)
            await send("answer", reply_to=str(reply_to))
            await incoming_message(received[0], None)
            async with sessions() as session:
                assert len((await session.scalars(select(Chat))).all()) == 1
                # Group history includes addressed text from senders without a grant.
                assert len((await session.scalars(select(Message))).all()) == 4
                assert len((await session.scalars(select(InboundEvent))).all()) == 4
                jobs = (await session.scalars(select(Job).order_by(Job.id))).all()
                assert [job.payload["command"] for job in jobs] == [None, "/ping"]
                assert all(job.payload["chat_settings"] == {"general": "visible"} for job in jobs)
                denied = await dispatch.dispatch_queued_message(
                    internal, bot_id, chat_id,
                    {**jobs[1].payload, "command": "/clear", "text": "/clear"},
                    session=session,
                )
                assert denied == "У вас нет права очищать историю этого чата."
            async with sessions.begin() as session:
                session.add(UserGrant(internal_bot_id=internal.id, user_id=str(huid), permission="use"))
            await send("hello", mention=True)
            await send("answer", reply_to=str(reply_to))
            await send("/CLEAR", mention=False)
            await send("after clear", mention=False)

        async with sessions() as session:
            jobs = (await session.scalars(select(Job).order_by(Job.id))).all()
            assert [(job.payload["is_mentioned"], job.payload["is_reply_to_bot"]) for job in jobs] == [
                (False, False), (False, False), (True, False), (False, True),
                (False, False), (False, False),
            ]
            assert jobs[3].payload["reply"]["message_id"] == str(reply_to)
            responses = [await dispatch.dispatch_queued_message(internal, bot_id, chat_id, job.payload, session=session)
                         for job in jobs]
            assert responses[:2] == ["", "pong"]
            assert all(response.startswith("Я принимаю только команды.") for response in responses[2:4])
            assert responses[4] == "История чата на платформе очищена."
            assert responses[5] == ""

        await incoming_message(received[0], None)
        assert await dispatch.dispatch_queued_message(
            internal, bot_id, chat_id, jobs[4].payload,
        ) == responses[4]
        async with sessions() as session:
            assert (await session.scalars(select(Message.body))).all() == ["after clear"]
            assert await session.scalar(select(Chat.id)) is not None
        await engine.dispose()
    asyncio.run(exercise())


def test_ingress_keeps_the_sender_name_and_zone(monkeypatch):
    from gateway import db
    from gateway.backend.bot import incoming_message
    from gateway.backend.models import Base, Bot, InternalBot, Job, Message, UserGrant

    async def exercise():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(db, "Session", sessions)
        bot_id, chat_id, huid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with sessions.begin() as session:
            session.add(Bot(id=bot_id, name="test", enabled=True))
            await session.flush()
            internal = InternalBot(botx_id=bot_id, name="agent")
            session.add(internal)
            await session.flush()
            session.add(UserGrant(internal_bot_id=internal.id, user_id=str(huid), permission="use"))
        # eXpress delivers the directory name and the device zone with every callback.
        incoming = SimpleNamespace(
            bot=SimpleNamespace(id=bot_id), chat=SimpleNamespace(id=chat_id, type="chat"),
            sender=SimpleNamespace(huid=huid, username="  <embed_mention>USER:x:</embed_mention> Иванов  Иван ",
                                   device=SimpleNamespace(timezone="Asia/Novosibirsk")),
            sync_id=uuid.uuid4(), body="привет", mentions=SimpleNamespace(contacts=[]), reply=None,
        )
        await incoming_message(incoming, None)
        async with sessions() as session:
            [job] = (await session.scalars(select(Job))).all()
            [stored] = (await session.scalars(select(Message))).all()
        name = "Иванов Иван"
        assert job.payload["sender_name"] == name and job.payload["sender_timezone"] == "Asia/Novosibirsk"
        assert stored.sender_name == name
        seen = []

        async def capture(_record, request, *, session=None):
            seen.append(request.metadata)
            return HandlerResult()

        monkeypatch.setattr(dispatch, "_dispatch_internal_reply", capture)
        await dispatch.dispatch_queued_message(internal, bot_id, chat_id, job.payload)
        assert seen[0]["sender_name"] == name and seen[0]["sender_timezone"] == "Asia/Novosibirsk"
        await engine.dispose()

    asyncio.run(exercise())


def test_template_group_hooks():
    class Example(BaseBot):
        @command("/go")
        async def go(self, request): return "command"
        async def on_mention(self, request): return "mention"
        async def on_reply(self, request): return "reply"
        async def on_group_message(self, request): return "all"
    def run(text, metadata=None):
        request = HandlerRequest("b", "c", "group", "u", "m", text, metadata=metadata or {})
        return asyncio.run(Example().dispatch(request)).text
    assert run("/go") == "command"
    assert run("hello", {"is_mentioned": True}) == "mention"
    assert run("hello", {"is_reply_to_bot": True}) == "reply"
    assert run("hello") == "all"
    assert asyncio.run(BaseBot().dispatch(HandlerRequest("b", "c", "group", "u", "m", "hello"))).text is None
