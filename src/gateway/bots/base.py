"""Базовый фреймворк ботов: ``BaseBot``, декоратор ``@command`` и реестр шаблонов.

Шаблоны регистрируются доверенным кодом приложения в момент импорта. Админ-API
может выбрать зарегистрированный идентификатор, но не может импортировать или
создавать произвольные классы.

Новые боты кладите в ``src/gateway/bots/`` рядом с ``example.py`` и
подключайте в ``src/gateway/bots/__init__.py``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar

from pybotx import BubbleMarkup, Button

if TYPE_CHECKING:
    from gateway.schemas import CreateChatRequest
    from gateway.services.work_requests import WorkContext

from gateway.backend.integrations import (
    EXTERNAL_SLUG_PATTERN,
    ExternalProtocol,
    HandlerRequest,
    HandlerResult,
)


@dataclass(frozen=True)
class CommandInfo:
    name: str
    description: str
    external_system: str | None = None
    protocol: ExternalProtocol = "rest"


@dataclass(frozen=True)
class _Command:
    info: CommandInfo
    method_name: str


def command(
    name: str,
    description: str = "",
    *,
    external_system: str | None = None,
    protocol: ExternalProtocol = "rest",
) -> Callable:
    """Mark an async BaseBot method as an explicit BotX message command."""
    normalized = name.strip().lower()
    if not re.fullmatch(r"/[a-z0-9][a-z0-9_-]*", normalized):
        raise ValueError("Bot template command must be a slash name such as '/ping'")
    if external_system is not None and not re.fullmatch(EXTERNAL_SLUG_PATTERN, external_system):
        raise ValueError("External system slug must be a lowercase slug")
    if protocol not in ("rest", "a2a"):
        raise ValueError("External system protocol must be rest or a2a")

    def decorate(method: Callable) -> Callable:
        method.__gateway_command__ = CommandInfo(
            normalized, description.strip(), external_system, protocol,
        )
        return method

    return decorate


class BaseBot:
    """Base class for one bot behavior template.

    Subclasses may override inherited command methods or register another
    method for an inherited command name. Text is routed by its chat context.
    Commands may declare an external system by slug via the command decorator.

    Class flags let the ingress adapt without knowing template ids:
    ``requires_grant_in_groups`` extends the personal-chat ``use`` grant to group
    commands. ``needs_sender_identity`` includes sender AD details for commands.
    ``legacy_summary`` enables the built-in ``/summary``. ``supports_work`` enables
    launches through the work requests API.
    """

    template_id = ""
    requires_grant_in_groups = False
    needs_sender_identity = False
    legacy_summary = True
    supports_work = False

    def prepare_work_chat(self, external_id: str, chat: CreateChatRequest) -> CreateChatRequest:
        """Choose the chat parameters for an external launch."""
        return chat

    def can_manage_work(self, members: list[dict], user_id: str) -> bool:
        """Implement the scenario's policy for using and closing work."""
        return False

    async def work_for_message(self, request: HandlerRequest) -> WorkContext | None:
        """Look up the work bound to this bot and group chat."""
        from gateway.services.work_requests import context_for_message

        return await context_for_message(request)

    async def submit_agent_message(
        self, request: HandlerRequest, *, text: str | None = None,
    ) -> str | None:
        """Queue message text or a command's explicit text for the assigned agent."""
        from gateway.backend.agents import handle_agent_text

        return await handle_agent_text(request, text=text)

    async def submit_work_message(
        self, request: HandlerRequest, *, text: str | None = None,
    ) -> str | None:
        """Check the work and authorization before queueing a message for its agent."""
        work = await self.work_for_message(request)
        if work is None or work.status != "active":
            return "В этом чате нет активных работ."
        if not self.can_manage_work(work.members, request.user_id):
            return "У вас нет права давать поручения по этим работам."
        return await self.submit_agent_message(request, text=text)

    async def close_work(self, request: HandlerRequest) -> str:
        """Apply the template's policy and close the work bound to this chat."""
        from gateway.services.work_requests import close

        return await close(request, self.can_manage_work)

    @command("/clear", "Очистить историю этого чата на платформе")
    async def clear(self, request: HandlerRequest) -> str:
        from gateway.services.messages import clear_chat_history

        return await clear_chat_history(request)

    @classmethod
    def _commands(cls) -> dict[str, _Command]:
        resolved: dict[str, _Command] = {}
        for parent in reversed(cls.__mro__):
            for method_name, method in parent.__dict__.items():
                info = getattr(method, "__gateway_command__", None)
                if not isinstance(info, CommandInfo):
                    continue
                # A decorated override of a method can rename its command.
                for inherited_name, inherited in tuple(resolved.items()):
                    if inherited.method_name == method_name and inherited_name != info.name:
                        del resolved[inherited_name]
                resolved[info.name] = _Command(info=info, method_name=method_name)
        return resolved

    @classmethod
    def command_catalog(cls) -> list[CommandInfo]:
        return [command.info for command in sorted(cls._commands().values(), key=lambda item: item.info.name)]

    @classmethod
    def native_commands(cls, *, is_group: bool, has_grant: bool) -> dict[str, str]:
        """Build the eXpress menu using the same command and grant rules as dispatch."""
        if not has_grant and (not is_group or cls.requires_grant_in_groups):
            return {}
        commands = {
            item.name: item.description for item in cls.command_catalog()
            if has_grant or item.name != "/clear"
        }
        if is_group and cls.legacy_summary:
            commands.setdefault("/summary", "Сделать сводку сообщений группы")
        return commands

    @classmethod
    def command_help(cls) -> str:
        return "\n".join(f"`{item.name}` — {item.description}" for item in cls.command_catalog())

    @staticmethod
    def bubble_reply(text: str, *rows: tuple[Button, ...]) -> HandlerResult:
        """Attach BotX buttons to a reply, with one tuple per row."""
        return HandlerResult(text=text, bubbles=BubbleMarkup([list(row) for row in rows]))

    @classmethod
    def has_command(cls, name: str | None) -> bool:
        return bool(name and name.strip().lower() in cls._commands())

    @staticmethod
    def command_name(request: HandlerRequest) -> str | None:
        if request.command:
            return request.command.strip().lower()
        if request.text.startswith("/"):
            return request.text.split(maxsplit=1)[0].lower()
        return None

    @classmethod
    def command_info(cls, name: str | None) -> CommandInfo | None:
        definition = cls._commands().get(name)
        return definition.info if definition else None

    async def on_message(self, request: HandlerRequest) -> HandlerResult | str | None:
        """Route ordinary text to the assigned agent by default."""
        return await self.submit_agent_message(request)

    async def on_group_message(self, request: HandlerRequest) -> HandlerResult | str | None:
        """Observe other group messages without replying by default."""
        return None

    async def on_mention(self, request: HandlerRequest) -> HandlerResult | str | None:
        return await self.on_message(request)

    async def on_reply(self, request: HandlerRequest) -> HandlerResult | str | None:
        return await self.on_message(request)

    async def answer_a2a_question(self, request: HandlerRequest) -> str | None:
        """Handle replies to an A2A pause before dispatching template commands or hooks."""
        from gateway import db
        from gateway.backend.agent_confirmations import admit_a2a_reply

        return await admit_a2a_reply(db.Session, request)

    async def dispatch(self, request: HandlerRequest) -> HandlerResult:
        command_name = self.command_name(request)
        definition = self._commands().get(command_name)
        if definition is not None:
            info = definition.info
            system = request.external_system
            if info.external_system and (system is None or not system.matches(info.external_system, info.protocol)):
                return HandlerResult(text=f"Внешняя система «{info.external_system}» ({info.protocol.upper()}) не настроена.")
            result = await getattr(self, definition.method_name)(request)
        elif request.chat_type == "group" and request.metadata.get("is_reply_to_bot"):
            result = await self.on_reply(request)
        elif request.chat_type == "group" and request.metadata.get("is_mentioned"):
            result = await self.on_mention(request)
        elif request.chat_type == "group" and not command_name:
            result = await self.on_group_message(request)
        else:
            result = await self.on_message(request)
        if isinstance(result, HandlerResult):
            return result
        if isinstance(result, str):
            return HandlerResult(text=result)
        if result is None:
            return HandlerResult()
        raise TypeError(
            f"{type(self).__name__} handlers must return HandlerResult, str, or None"
        )


TemplateT = TypeVar("TemplateT", bound=type[BaseBot])


@dataclass(frozen=True)
class TemplateRegistration:
    id: str
    name: str
    description: str
    bot_class: type[BaseBot]


TEMPLATE_REGISTRY: dict[str, TemplateRegistration] = {}


def register_template(
    template_id: str,
    *,
    name: str,
    description: str = "",
) -> Callable[[TemplateT], TemplateT]:
    """Register one trusted BaseBot class under an admin-selectable id."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", template_id):
        raise ValueError("Template id must be a lowercase slug")
    if not name.strip():
        raise ValueError("Template name is required")

    def decorate(bot_class: TemplateT) -> TemplateT:
        if not issubclass(bot_class, BaseBot):
            raise TypeError("Registered templates must subclass BaseBot")
        existing = TEMPLATE_REGISTRY.get(template_id)
        if existing and existing.bot_class is not bot_class:
            raise ValueError(f"Template id '{template_id}' is already registered")
        bot_class.template_id = template_id
        TEMPLATE_REGISTRY[template_id] = TemplateRegistration(
            id=template_id,
            name=name.strip(),
            description=description.strip(),
            bot_class=bot_class,
        )
        return bot_class

    return decorate


def get_template(template_id: str) -> TemplateRegistration | None:
    return TEMPLATE_REGISTRY.get(command_backend_id(template_id))


def command_backend_id(template_id: str) -> str:
    # Older bots used the agent as a template. Keep their binding and give them
    # the standard command backend until an admin selects a different one.
    return "echo" if template_id == "agent" else template_id


def message_command(text: str) -> str | None:
    return text.split(maxsplit=1)[0].lower() if text.startswith("/") else None


def template_catalog() -> list[dict]:
    return [
        {
            "id": registration.id,
            "name": registration.name,
            "description": registration.description,
            "commands": [
                {
                    "name": item.name,
                    "description": item.description,
                    **({"external_system": item.external_system, "protocol": item.protocol} if item.external_system else {}),
                }
                for item in registration.bot_class.command_catalog()
            ] + (
                [{"name": "/summary", "description": "Составить сводку группового чата"}]
                if registration.bot_class.legacy_summary and not registration.bot_class.has_command("/summary")
                else []
            ),
        }
        for registration in sorted(TEMPLATE_REGISTRY.values(), key=lambda item: item.id)
    ]
