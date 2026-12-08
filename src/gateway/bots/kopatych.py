"""Копатыч — бот команд для поручений ML Portal (Почемучки).

Вся механика поручений — приём текстом, ответы на уточнения, опрос и доставка
событий — живёт в ``gateway.backend.assignments``. Этот модуль объявляет только
команды пользователя. Обычный текст Копатыч не обрабатывает: поведение
наследуется от ``BaseBot.on_message`` и направляет сообщение агенту,
назначенному боту.
"""

from gateway.backend.assignments import cancel_assignment
from gateway.backend.integrations import HandlerRequest

from .base import BaseBot, command, register_template


@register_template(
    "kopatych", name="Копатыч", description="Передаёт поручения в ML Portal и возвращает уточнения и результат.",
)
class KopatychBot(BaseBot):
    requires_grant_in_groups = True
    needs_sender_identity = True
    legacy_summary = False

    @command("/help", "Показать команды Копатыча")
    async def help(self, request: HandlerRequest) -> str:
        return ("Чтобы отменить поручение, отправьте /cancel ответом на сообщение о нём. "
                "Чтобы очистить историю чата на платформе, отправьте /clear. "
                "Обычный текст обрабатывает агент, назначенный этому боту.")

    @command("/cancel", "Отменить поручение, на сообщение о котором вы отвечаете")
    async def cancel(self, request: HandlerRequest) -> str | None:
        return await cancel_assignment(request)
