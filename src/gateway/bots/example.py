"""Исполняемый пример команд, текстовых событий и работ через внешний API."""

import httpx
from fastapi import HTTPException
from pybotx import Button

from gateway.backend.connectors import RestConnector
from gateway.backend.integrations import HandlerRequest, HandlerResult
from gateway.schemas import CreateChatRequest

from .base import BaseBot, command, register_template


@register_template(
    "example",
    name="Пример бота",
    description="Учебный шаблон с текстовыми событиями, REST, агентом и работами.",
)
class ExampleBot(BaseBot):
    # Команды в группе требуют use. Для чтения работ действуют правила шаблона.
    requires_grant_in_groups = True
    supports_work = True

    @command("/help", "Показать команды шаблона")
    async def help(self, request: HandlerRequest) -> HandlerResult:
        return self.bubble_reply(
            self.command_help(),
            (Button(label="Поздороваться", command="/hello"), Button(label="Тип чата", command="/chat")),
        )

    @command("/hello", "Поздороваться с пользователем")
    async def hello(self, request: HandlerRequest) -> HandlerResult:
        name = request.metadata.get("sender_name") or "друг"
        return HandlerResult(text=f"Привет, {name}!")

    @command("/chat", "Показать тип текущего чата")
    async def chat_info(self, request: HandlerRequest) -> str:
        where = "личном чате" if request.chat_type == "personal" else "группе"
        return f"Вы пишете в {where}."

    # Создайте REST-подключение status-api с базовым URL нужного сервиса.
    @command("/status", "Проверить состояние внешнего сервиса", external_system="status-api")
    async def service_status(self, request: HandlerRequest) -> str:
        connector = RestConnector(request.require_external_system())
        try:
            response = await connector.request("GET", "status")
            data = response.json()
        except (httpx.HTTPError, ValueError):
            return "Сервис состояния сейчас недоступен."
        status = data.get("status") if isinstance(data, dict) else None
        return f"Состояние сервиса — {status}" if isinstance(status, str) else "Некорректный ответ сервиса."

    # Команда проверяет привязку по слагу. /ask и /work отправляют задания через агента.
    @command("/a2a-route", "Показать подключение A2A", external_system="pochemuchka", protocol="a2a")
    async def a2a_route(self, request: HandlerRequest) -> str:
        return f"Подключение A2A — {request.require_external_system().name}."

    @command("/ask", "Передать вопрос назначенному агенту")
    async def ask(self, request: HandlerRequest) -> str | None:
        parts = request.text.split(maxsplit=1)
        if len(parts) != 2:
            return "Укажите вопрос после /ask."
        if await self.work_for_message(request) is not None:
            return "В чате работ отправляйте поручения через /work."
        return await self.submit_agent_message(request, text=parts[1])

    def prepare_work_chat(self, external_id: str, chat: CreateChatRequest) -> CreateChatRequest:
        # При запуске по API шаблон выбирает параметры чата и правила сценария.
        if not any(user.role == "admin" for user in chat.users):
            raise HTTPException(422, "Work requires at least one administrator")
        return chat

    def can_manage_work(self, members: list[dict], user_id: str) -> bool:
        return any(member["user_huid"] == user_id and member["role"] == "admin" for member in members)

    @command("/work", "Передать поручение в рамках текущих работ")
    async def work(self, request: HandlerRequest) -> str | None:
        parts = request.text.split(maxsplit=1)
        if len(parts) != 2:
            return "Укажите поручение после /work."
        return await self.submit_work_message(request, text=parts[1])

    @command("/work-status", "Показать статус текущих работ")
    async def work_status(self, request: HandlerRequest) -> str:
        work = await self.work_for_message(request)
        if work is None or not any(member["user_huid"] == request.user_id for member in work.members):
            return "Вам недоступны работы этого чата."
        return f"Работы по заявке {work.external_id} · {work.status}"

    @command("/close", "Закрыть текущие работы")
    async def finish_work(self, request: HandlerRequest) -> str:
        return await self.close_work(request)

    async def on_message(self, request: HandlerRequest) -> str:
        return "Введите /help для списка команд или /ask с вопросом к агенту."

    async def on_group_message(self, request: HandlerRequest) -> str | None:
        # Отвечаем на один явный триггер. None оставляет остальные сообщения без ответа.
        if request.text.strip().casefold() == "пример: пинг":
            return "Пример получил обычное сообщение группы."
        return None

    async def on_mention(self, request: HandlerRequest) -> str:
        return "Вижу упоминание. Введите /help, чтобы выбрать команду."

    async def on_reply(self, request: HandlerRequest) -> str:
        return "Вижу ответ на сообщение бота."
