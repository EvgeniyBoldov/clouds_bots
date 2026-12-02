"""Пример бота для разработки новых шаблонов.

Скопируйте этот файл, переименуйте класс и идентификатор шаблона — и добавьте
модуль в импорт в ``src/gateway/bots/__init__.py``. После пересборки шаблон
появится в списке админки (раздел «Внутренние боты») и его можно привязать
к BotX-аккаунту.

Минимальный бот — это подкласс ``BaseBot`` с декоратором ``@register_template``
и методами-командами с декоратором ``@command``.
"""

from gateway.backend.integrations import HandlerRequest, HandlerResult

from .base import BaseBot, command, register_template


@register_template(
    # Идентификатор хранится в БД у внутреннего бота (поле template_id),
    # поэтому выбирайте стабильный слаг из латиницы, цифр и дефисов.
    "example",
    name="Пример бота",
    description="Учебный шаблон: две команды и обработка обычного текста.",
)
class ExampleBot(BaseBot):
    """Пример бота: наследуется от BaseBot и объявляет команды.

    Флаги класса (см. докстринг ``BaseBot``):
    ``requires_grant_in_groups`` — требовать персональный доступ «use» и в
    группах; ``needs_sender_identity`` — передавать AD-логин/домен отправителя;
    ``legacy_summary`` — включать встроенную команду ``/summary``.
    """

    # ------------------------------------------------------------------
    # Так объявляется команда. Аргументы декоратора @command:
    #   1. имя команды со слэшем, например "/hello";
    #   2. описание — попадает в каталог команд и в ответ /help;
    #   3. (необязательно) external_system="slug" — слаг внешней системы,
    #      если команде нужно REST/A2A-подключение из раздела «Внешние
    #      системы»; protocol="a2a" выбирает протокол A2A (по умолчанию "rest").
    #
    # Метод принимает HandlerRequest и возвращает HandlerResult, str или None
    # (None — промолчать). Команды могут наследоваться и переопределяться.
    # ------------------------------------------------------------------
    @command("/hello", "Поздороваться с пользователем")
    async def hello(self, request: HandlerRequest) -> HandlerResult:
        # request.user_id — HUID отправителя; request.metadata["sender_name"] —
        # его имя из каталога eXpress (может быть None).
        name = request.metadata.get("sender_name") or "друг"
        return HandlerResult(text=f"Привет, {name}!")

    @command("/chat", "Показать тип текущего чата")
    async def chat_info(self, request: HandlerRequest) -> HandlerResult:
        # request.chat_type — "personal" или "group".
        where = "личном чате" if request.chat_type == "personal" else "группе"
        return HandlerResult(text=f"Вы пишете в {where}.")

    # Обычный текст здесь не объявляется: он достаётся от BaseBot.on_message,
    # который по умолчанию направляет сообщение агенту, назначенному боту
    # (без агента бот отвечает, что принимает только команды). Если нужен свой
    # обработчик текста — переопределите async def on_message(self, request).
    # Для групп есть отдельные хуки: on_group_message (обычное сообщение),
    # on_mention (структурированное упоминание бота) и on_reply (ответ на
    # сообщение бота); команды всегда имеют приоритет над ними.
