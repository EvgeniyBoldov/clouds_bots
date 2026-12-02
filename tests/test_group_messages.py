import asyncio
import uuid
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway.backend.integrations import HandlerRequest
from gateway.bots.base import BaseBot, command


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


def test_group_history_and_routing(monkeypatch):
    from gateway import main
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
        monkeypatch.setattr(main, "Session", sessions)
        bot_id, chat_id, huid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        async with sessions.begin() as session:
            session.add(Bot(id=bot_id, name="test", enabled=True))
            await session.flush()
            internal = InternalBot(botx_id=bot_id, name="test handler")
            session.add(internal)
        def message(body, mention=False, reply=False):
            return SimpleNamespace(bot=SimpleNamespace(id=bot_id), chat=SimpleNamespace(id=chat_id, type="group_chat"),
                sender=SimpleNamespace(huid=huid), sync_id=uuid.uuid4(), body=body,
                mentions=SimpleNamespace(contacts=[SimpleNamespace(entity_id=bot_id)] if mention else []),
                reply=SimpleNamespace(author_id=bot_id, sync_id=uuid.uuid4(), body="bot message") if reply else None)
        events = [message("ordinary"), message("/ping"), message("hello", mention=True), message("answer", reply=True)]
        for event in events:
            await incoming_message(event, None)
        await incoming_message(events[0], None)
        async with sessions() as session:
            assert len((await session.scalars(select(Chat))).all()) == 1
            # Group history is stored for every message regardless of grants.
            assert len((await session.scalars(select(Message))).all()) == 4
            assert len((await session.scalars(select(InboundEvent))).all()) == 4
            jobs = (await session.scalars(select(Job).order_by(Job.id))).all()
            # Addressed text (mention or reply) needs a "use" grant; commands and
            # ordinary group messages do not.
            assert [(job.payload["command"], job.payload["is_mentioned"], job.payload["is_reply_to_bot"])
                    for job in jobs] == [(None, False, False), ("/ping", False, False)]
        async with sessions.begin() as session:
            session.add(UserGrant(internal_bot_id=internal.id, user_id=str(huid), permission="use"))
        await incoming_message(message("hello", mention=True), None)
        await incoming_message(message("answer", reply=True), None)
        async with sessions() as session:
            jobs = (await session.scalars(select(Job).order_by(Job.id))).all()
            assert len(jobs) == 4
            assert jobs[2].payload["is_mentioned"]
            assert jobs[3].payload["is_reply_to_bot"]
        await engine.dispose()
    asyncio.run(exercise())


def test_ingress_keeps_the_sender_name_and_zone(monkeypatch):
    from gateway import main
    from gateway.backend.bot import incoming_message
    from gateway.backend.models import Base, Bot, InternalBot, Job, Message, UserGrant

    async def exercise():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(main, "Session", sessions)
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

        async def capture(_record, request):
            seen.append(request.metadata)
            return ""

        monkeypatch.setattr(main, "dispatch_internal_bot_message", capture)
        await main.dispatch_queued_message(internal, bot_id, chat_id, job.payload)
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
