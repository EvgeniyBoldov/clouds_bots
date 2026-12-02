"""Echo Bot — встроенный шаблон по умолчанию: справка и проверка связи."""

from gateway.backend.integrations import HandlerRequest, HandlerResult

from .base import BaseBot, command, register_template


@register_template(
    "echo",
    name="Echo Bot",
    description="Команды справки и проверки связи.",
)
class EchoBot(BaseBot):
    @command("/help", "Показать команды этого шаблона")
    async def help(self, request: HandlerRequest) -> HandlerResult:
        lines = [f"{item.name} — {item.description}" for item in self.command_catalog()]
        return HandlerResult(text="Доступные команды:\n" + "\n".join(lines))

    @command("/ping", "Проверить доступность бота")
    async def ping(self, request: HandlerRequest) -> HandlerResult:
        return HandlerResult(text="pong")
