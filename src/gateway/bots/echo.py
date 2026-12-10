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
        return HandlerResult(text="Доступные команды:\n" + self.command_help())

    @command("/ping", "Проверить доступность бота")
    async def ping(self, request: HandlerRequest) -> HandlerResult:
        return HandlerResult(text="pong")
