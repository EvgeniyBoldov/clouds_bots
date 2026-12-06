"""Group work started from a change-management system."""

from fastapi import HTTPException

from gateway.backend.integrations import HandlerRequest
from gateway.schemas import CreateChatRequest

from .base import BaseBot, command, register_template


@register_template(
    "change-management",
    name="Ченжменеджмент",
    description="Работы по заявке в групповом чате с поручениями в Почемучку.",
)
class ChangeManagementBot(BaseBot):
    supports_work = True
    legacy_summary = False

    def prepare_work_chat(self, external_id: str, chat: CreateChatRequest) -> CreateChatRequest:
        if not any(user.role == "admin" for user in chat.users):
            raise HTTPException(422, "Work requires at least one administrator")
        return chat

    def can_manage_work(self, members: list[dict], user_id: str) -> bool:
        return any(member["user_huid"] == user_id and member["role"] == "admin" for member in members)

    async def on_message(self, request: HandlerRequest) -> str | None:
        return await self.submit_work_message(request)

    @command("/work", "Отправить поручение по текущим работам")
    async def delegate(self, request: HandlerRequest) -> str | None:
        parts = request.text.split(maxsplit=1)
        if len(parts) != 2:
            return "Укажите поручение после /work."
        return await self.submit_work_message(request, text=parts[1])

    @command("/close", "Закрыть текущие работы")
    async def finish_work(self, request: HandlerRequest) -> str:
        return await self.close_work(request)
