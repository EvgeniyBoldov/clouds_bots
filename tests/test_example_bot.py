"""The example template: командные обработчики, REST-проверка и работы."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from gateway.backend.integrations import ExternalSystem, HandlerRequest
from gateway.bots.example import ExampleBot
from gateway.schemas import ChatMemberRequest, CreateChatRequest
from gateway.services.work_requests import WorkContext


def request(text: str, command_name: str | None = None, **overrides) -> HandlerRequest:
    values = {
        "bot_id": "123e4567-e89b-12d3-a456-426655440000",
        "chat_id": "123e4567-e89b-12d3-a456-426655440001",
        "chat_type": "group",
        "user_id": "123e4567-e89b-12d3-a456-426655440002",
        "message_id": "message-1",
        "text": text,
        "command": command_name,
    }
    values.update(overrides)
    return HandlerRequest(**values)


def dispatch(bot: ExampleBot, message: HandlerRequest):
    return asyncio.run(bot.dispatch(message))


def test_help_hello_and_chat_info():
    bot = ExampleBot()
    help_result = dispatch(bot, request("/help", "/help"))
    assert "`/hello`" in help_result.text and "`/chat`" in help_result.text
    [row] = help_result.bubbles
    assert [button.command for button in row] == ["/hello", "/chat"]

    assert dispatch(bot, request("/hello", "/hello")).text == "Привет, друг!"
    named = request("/hello", "/hello", metadata={"sender_name": "Иван"})
    assert dispatch(bot, named).text == "Привет, Иван!"
    assert dispatch(bot, request("/chat", "/chat")).text == "Вы пишете в группе."
    personal = replace(request("/chat", "/chat"), chat_type="personal")
    assert dispatch(bot, personal).text == "Вы пишете в личном чате."


def status_system() -> ExternalSystem:
    return ExternalSystem(
        1, "Status", "https://status.example.org/api/v1", "none", None,
        "status-api", "rest",
    )


def test_status_reports_the_service_state(monkeypatch):
    async def respond(_self, method, **_kwargs):
        assert method == "GET"
        return httpx.Response(200, json={"status": "ok"})

    monkeypatch.setattr(ExternalSystem, "request", respond)
    message = replace(request("/status", "/status"), external_system=status_system())
    assert dispatch(ExampleBot(), message).text == "Состояние сервиса — ok"


@pytest.mark.parametrize("response", [
    httpx.Response(200, json=["not-a-mapping"]),
    httpx.Response(200, json={"status": 42}),
])
def test_status_rejects_unexpected_bodies(monkeypatch, response):
    async def respond(_self, _method, **_kwargs):
        return response

    monkeypatch.setattr(ExternalSystem, "request", respond)
    message = replace(request("/status", "/status"), external_system=status_system())
    assert dispatch(ExampleBot(), message).text == "Некорректный ответ сервиса."


@pytest.mark.parametrize("error", [httpx.ConnectError("down"), ValueError("bad json")])
def test_status_hides_transport_failures(monkeypatch, error):
    async def respond(_self, _method, **_kwargs):
        raise error

    monkeypatch.setattr(ExternalSystem, "request", respond)
    message = replace(request("/status", "/status"), external_system=status_system())
    assert dispatch(ExampleBot(), message).text == "Сервис состояния сейчас недоступен."


def test_a2a_route_requires_the_connection():
    message = request("/a2a-route", "/a2a-route")
    assert "не настроена" in dispatch(ExampleBot(), message).text

    system = ExternalSystem(2, "Pochemuchka", "https://portal.test", "none", None, "pochemuchka", "a2a")
    resolved = replace(message, external_system=system)
    assert dispatch(ExampleBot(), resolved).text == "Подключение A2A — Pochemuchka."


def test_ask_requires_text_and_defers_to_work_chats(monkeypatch):
    bot = ExampleBot()
    assert dispatch(bot, request("/ask", "/ask")).text == "Укажите вопрос после /ask."

    work = WorkContext(
        request_id="123e4567-e89b-12d3-a456-426655440010",
        external_id="REQ-1", status="active", members=[],
    )
    monkeypatch.setattr(ExampleBot, "work_for_message", AsyncMock(return_value=work))
    assert dispatch(bot, request("/ask вопрос", "/ask")).text == (
        "В чате работ отправляйте поручения через /work."
    )


def test_ask_submits_text_to_the_agent(monkeypatch):
    queue = AsyncMock(return_value=None)
    monkeypatch.setattr(ExampleBot, "work_for_message", AsyncMock(return_value=None))
    monkeypatch.setattr(ExampleBot, "submit_agent_message", queue)
    assert dispatch(ExampleBot(), request("/ask Проверь статус", "/ask")).text is None
    queue.assert_awaited_once()
    assert queue.await_args.kwargs["text"] == "Проверь статус"


def work(members: list[dict], status: str = "active") -> WorkContext:
    return WorkContext(
        request_id="123e4567-e89b-12d3-a456-426655440010",
        external_id="REQ-1", status=status, members=members,
    )


def test_prepare_work_chat_and_management_policy():
    bot = ExampleBot()
    user = ChatMemberRequest(mail="user@example.org", role="user")
    admin = ChatMemberRequest(mail="admin@example.org", role="admin")
    chat = CreateChatRequest(chat_name="Work", users=[admin])
    assert bot.prepare_work_chat("REQ-1", chat) is chat

    with pytest.raises(HTTPException) as failure:
        bot.prepare_work_chat("REQ-1", CreateChatRequest(chat_name="Work", users=[user]))
    assert failure.value.status_code == 422

    members = [{"user_huid": "u1", "role": "admin"}, {"user_huid": "u2", "role": "user"}]
    assert bot.can_manage_work(members, "u1") is True
    assert bot.can_manage_work(members, "u2") is False
    assert bot.can_manage_work(members, "missing") is False


def test_work_requires_text_and_active_permission(monkeypatch):
    bot = ExampleBot()
    assert dispatch(bot, request("/work", "/work")).text == "Укажите поручение после /work."

    submit = AsyncMock(return_value=None)
    monkeypatch.setattr(ExampleBot, "work_for_message", AsyncMock(return_value=None))
    monkeypatch.setattr(ExampleBot, "submit_agent_message", submit)
    assert dispatch(bot, request("/work поручение", "/work")).text == (
        "В этом чате нет активных работ."
    )
    submit.assert_not_awaited()

    members = [{"user_huid": "someone", "role": "admin"}]
    monkeypatch.setattr(ExampleBot, "work_for_message", AsyncMock(return_value=work(members)))
    assert dispatch(bot, request("/work поручение", "/work")).text == (
        "У вас нет права давать поручения по этим работам."
    )

    member = request("/work поручение", "/work")
    members[0]["user_huid"] = member.user_id
    monkeypatch.setattr(ExampleBot, "submit_agent_message", submit)
    assert dispatch(bot, member).text is None
    submit.assert_awaited_once()


def test_work_status_is_scoped_to_members(monkeypatch):
    bot = ExampleBot()
    monkeypatch.setattr(ExampleBot, "work_for_message", AsyncMock(return_value=None))
    assert dispatch(bot, request("/work-status", "/work-status")).text == (
        "Вам недоступны работы этого чата."
    )

    members = [{"user_huid": "other", "role": "admin"}]
    monkeypatch.setattr(ExampleBot, "work_for_message", AsyncMock(return_value=work(members)))
    assert dispatch(bot, request("/work-status", "/work-status")).text == (
        "Вам недоступны работы этого чата."
    )

    message = request("/work-status", "/work-status")
    members[0]["user_huid"] = message.user_id
    assert dispatch(bot, message).text == "Работы по заявке REQ-1 · active"


def test_close_work_delegates_to_the_template_policy():
    bot = ExampleBot()
    bot.close_work = AsyncMock(return_value="Работы закрыты.")
    assert dispatch(bot, request("/close", "/close")).text == "Работы закрыты."
    bot.close_work.assert_awaited_once()


def test_text_hooks():
    bot = ExampleBot()
    bot.submit_agent_message = AsyncMock(return_value="Ответ агента")
    assert dispatch(bot, request("пример: пинг")).text == "Пример получил обычное сообщение группы."
    assert dispatch(bot, request("что-то")).text is None
    bot.submit_agent_message.assert_not_awaited()
    addressed = [
        request("привет", metadata={"is_mentioned": True}),
        request("привет", metadata={"is_reply_to_bot": True}),
        replace(request("просто текст"), chat_type="personal"),
    ]
    for message in addressed:
        assert dispatch(bot, message).text == "Ответ агента"
    assert bot.submit_agent_message.await_count == len(addressed)
