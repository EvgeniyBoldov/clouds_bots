"""Pydantic request models for the public and admin HTTP APIs.

Models live here so routers stay focused on HTTP behaviour and services can
share the same validation types without importing each other.
"""
import ssl
import uuid
from typing import Literal

import httpx
from pydantic import (
    AnyHttpUrl,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)

from .backend.integrations import (
    A2A_SOURCE_PATTERN,
    EXTERNAL_SLUG_PATTERN,
    ExternalAuthType,
    ExternalProtocol,
    api_key_header,
)


class JournalQuery(BaseModel):
    before_id: int | None = Field(default=None, ge=1, le=2_147_483_647)
    limit: int = Field(default=50, ge=1, le=50)
    reference: str | None = Field(default=None, min_length=1, max_length=255)
    status: str | None = Field(default=None, max_length=24)
    kind: str | None = Field(default=None, max_length=24)
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_range(self):
        if self.since and self.until and self.since >= self.until:
            raise ValueError("Начало периода должно быть раньше конца.")
        return self


class AdminLogin(BaseModel):
    token: str


class BotXCreateRequest(BaseModel):
    bot_id: uuid.UUID
    cts_url: AnyHttpUrl
    secret_key: str = Field(min_length=1, max_length=4096)
    slug: str | None = Field(default=None, pattern=EXTERNAL_SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=200)


class BotCreateRequest(BotXCreateRequest):
    template_id: str = Field(default="echo", min_length=1, max_length=64)


class BotTemplateUpdate(BaseModel):
    template_id: str = Field(min_length=1, max_length=64)


class BotTestMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    reply_to: uuid.UUID | None = None


class BotAccessRequest(BaseModel):
    system_id: int = Field(gt=0)
    auth_type: ExternalAuthType
    auth_header_name: str | None = None
    token: SecretStr | None = None
    source: str | None = Field(default=None, pattern=A2A_SOURCE_PATTERN)
    enabled: bool = True

    @field_validator("auth_header_name")
    @classmethod
    def validate_header(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is not None:
            if info.data.get("auth_type") != "api_key":
                raise ValueError("Имя заголовка задаётся для авторизации API-ключом.")
            api_key_header(value)
        return value


class InternalBotAccessRequest(BaseModel):
    accesses: list[BotAccessRequest] | None = None


class InternalBotRequest(InternalBotAccessRequest):
    a2a_confirmation_enabled: bool | None = None
    a2a_input_enabled: bool | None = None
    slug: str | None = Field(default=None, pattern=EXTERNAL_SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=200)
    template_id: str = Field(min_length=1, max_length=64)
    groups_enabled: bool = True
    # Accepted for older API clients; history follows groups_enabled.
    group_history_enabled: bool = True
    botx_id: uuid.UUID | None = None
    # The agent that thinks for this bot ("brain"); one agent per bot and one bot per agent.
    agent_id: int | None = Field(default=None, ge=1, le=2_147_483_647)


class AgentRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    model_config = {"extra": "forbid"}
    llm_id: int | None = Field(default=None, ge=1, le=2_147_483_647)
    planner_system_id: int | None = Field(default=None, gt=0)
    a2a_target_ids: list[int] | None = Field(default=None, max_length=20)
    prompt: str | None = Field(default=None, min_length=1, max_length=200_000)
    expected_revision: int | None = Field(default=None, ge=1)
    author: str | None = Field(default=None, max_length=100)


class LLMRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    # Existing API clients can still specify a connector and auth profile explicitly.
    connector: Literal["openai_http", "litellm_http"] | None = None
    base_url: str = Field(min_length=1, max_length=500)
    model: str = Field(min_length=1, max_length=255)
    # Absent or empty on update keeps the stored key; clear_api_key removes it.
    api_key: SecretStr | None = Field(default=None, max_length=4096)
    clear_api_key: bool = False
    auth_header_name: str | None = Field(
        default=None, max_length=128, pattern=r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$"
    )
    auth_scheme: Literal["raw", "bearer"] | None = None
    verify_tls: bool = True
    ca_bundle: str | None = Field(default=None, max_length=65_536)
    timeout_seconds: int = Field(default=60, ge=1, le=600)

    @field_validator("ca_bundle")
    @classmethod
    def validate_ca_bundle(cls, value: str | None) -> str | None:
        if not value or not value.strip():
            return None
        value = value.strip()
        try:
            ssl.create_default_context(cadata=value)
        except (OSError, ValueError):
            raise ValueError("Укажите корректный набор PEM-сертификатов для LLM.") from None
        return value

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        try:
            parsed = httpx.URL(value)
        except httpx.InvalidURL:
            raise ValueError("Укажите корректный HTTP(S)-адрес LLM.") from None
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.host
            or parsed.query
            or parsed.fragment
            or parsed.userinfo
        ):
            raise ValueError("Укажите HTTP(S)-адрес LLM без параметров и учётных данных.")
        return value

    @field_validator("model")
    @classmethod
    def validate_model(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Укажите имя модели.")
        return value.strip()


class BotXBindingRequest(BaseModel):
    internal_bot_id: uuid.UUID | None


class BotXUpdateRequest(BaseModel):
    internal_bot_id: uuid.UUID | None = None
    slug: str | None = Field(default=None, pattern=EXTERNAL_SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=200)
    cts_url: AnyHttpUrl | None = None
    secret_key: str | None = Field(default=None, min_length=1, max_length=4096)


class BotXSecretKeyRequest(BaseModel):
    secret_key: str = Field(min_length=1, max_length=4096)


class GrantRequest(BaseModel):
    internal_bot_id: uuid.UUID | None = None
    bot_id: uuid.UUID | None = None
    identity_type: Literal["email", "ad", "huid"]
    identity: str = Field(min_length=1, max_length=320)
    ad_domain: str | None = Field(default=None, max_length=255)
    permission: Literal["use"] = "use"
    resolved_huid: uuid.UUID | None = None


class ChatSettings(BaseModel):
    bot_id: uuid.UUID
    chat_id: uuid.UUID
    history_enabled: bool = True
    handler_name: str | None = None


class ExternalA2ARequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=1500)
    slug: str = Field(pattern=EXTERNAL_SLUG_PATTERN)

    @field_validator("name", "description", "slug")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Введите название, слаг и описание возможностей.")
        return value.strip()


class NotificationRouteRequest(BaseModel):
    chat_ids: list[uuid.UUID] = Field(default_factory=list, max_length=100)


class NotificationRouteInput(NotificationRouteRequest):
    bot_id: uuid.UUID


class NotificationIntegrationRequest(BaseModel):
    model_config = {"extra": "forbid"}
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    slug: str | None = Field(default=None, pattern=EXTERNAL_SLUG_PATTERN)
    protocol: ExternalProtocol | None = None
    routes: list[NotificationRouteInput] | None = Field(default=None, max_length=100)
    outbound_url: AnyHttpUrl | None = None
    verify_tls: bool = True
    # Confirms deleting the system's A2A agents when the protocol leaves A2A.
    delete_a2a_agents: bool = False

    @field_validator("outbound_url")
    @classmethod
    def validate_outbound_url(cls, value):
        if value is not None and len(str(value)) > 2048:
            raise ValueError("Длина адреса не должна превышать 2048 символов.")
        if value is not None and (
            value.username is not None or value.password is not None or value.fragment is not None
        ):
            raise ValueError("Укажите адрес API без учётных данных и фрагмента.")
        if value is not None and value.port == 0:
            raise ValueError("Укажите порт от 1 до 65535.")
        return value

    @field_validator("name", "description", mode="before")
    @classmethod
    def strip_text(cls, value):
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("Text must not contain null characters")
            return value.strip()
        return value


class IntegrationTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purpose: Literal["notification"] = "notification"


class MessageContent(BaseModel):
    text: str

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Message text must be non-blank and contain no null characters")
        return value


class SendMessageRequest(MessageContent):
    bot_id: uuid.UUID | None = None
    bot_slug: str | None = Field(default=None, pattern=EXTERNAL_SLUG_PATTERN)
    botx_slug: str | None = Field(default=None, pattern=EXTERNAL_SLUG_PATTERN)
    run_id: uuid.UUID | None = None
    chat_id: uuid.UUID | None = None
    user_huid: uuid.UUID | None = None
    email: str | None = None

    @model_validator(mode="after")
    def validate_recipient(self) -> "SendMessageRequest":
        if sum(value is not None for value in (self.bot_id, self.bot_slug, self.botx_slug)) > 1:
            raise ValueError("Specify only one of bot_slug, botx_slug or bot_id")
        targets = (self.chat_id, self.run_id, self.user_huid, self.email)
        if sum(target is not None for target in targets) != 1:
            raise ValueError("Specify exactly one of chat_id, run_id, user_huid or email")
        if self.email is not None and (
            "@" not in self.email or any(char.isspace() for char in self.email)
        ):
            raise ValueError("Email address is invalid")
        return self


class BotXNotifyRequest(MessageContent):
    """Сообщение из модалки «Отправить сообщение» на карточке BotX в админке."""

    email: str = Field(min_length=3, max_length=320)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        value = value.strip()
        if "@" not in value or any(char.isspace() for char in value):
            raise ValueError("Email address is invalid")
        return value


class ChatMessageRequest(MessageContent):
    model_config = ConfigDict(extra="forbid")

    bot_id: uuid.UUID | None = None
    chat_id: uuid.UUID | None = None


class ChatMemberRequest(BaseModel):
    mail: str = Field(min_length=3, max_length=320)
    role: Literal["admin", "user"] = "user"

    @field_validator("mail")
    @classmethod
    def validate_mail(cls, value: str) -> str:
        value = value.strip().casefold()
        if "@" not in value or any(char.isspace() for char in value):
            raise ValueError("Email address is invalid")
        return value


class CreateChatRequest(BaseModel):
    bot_id: uuid.UUID | None = None
    chat_name: str = Field(min_length=1, max_length=200)
    bot_slug: str | None = Field(default=None, pattern=EXTERNAL_SLUG_PATTERN)
    users: list[ChatMemberRequest] = Field(min_length=1, max_length=100)

    @field_validator("chat_name")
    @classmethod
    def validate_chat_name(cls, value: str) -> str:
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("Chat name is required")
        return value

    @model_validator(mode="after")
    def validate_members(self) -> "CreateChatRequest":
        mails = [user.mail for user in self.users]
        if len(set(mails)) != len(mails):
            raise ValueError("Duplicate emails in the member list")
        return self


class UserLookupRequest(BaseModel):
    bot_id: uuid.UUID | None = None
    email: str | None = None
    ad_login: str | None = None
    ad_domain: str | None = None

    @model_validator(mode="after")
    def validate_lookup(self) -> "UserLookupRequest":
        if self.email is not None:
            if (
                not self.email.strip()
                or "@" not in self.email
                or any(char.isspace() for char in self.email)
            ):
                raise ValueError("Email address is invalid")
            if self.ad_login is not None or self.ad_domain is not None:
                raise ValueError("Specify email or AD login and domain")
        elif not self.ad_login or not self.ad_domain:
            raise ValueError("Specify email or both ad_login and ad_domain")
        return self


class WorkCredentialInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_slug: str = Field(min_length=1, max_length=255)
    auth_type: Literal["token", "bearer", "basic", "api_key"]
    payload: dict = Field(repr=False)


class StartWorkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_slug: str = Field(pattern=EXTERNAL_SLUG_PATTERN)
    chat_name: str = Field(min_length=1, max_length=200)
    users: list[ChatMemberRequest] = Field(min_length=1, max_length=100)
    launch_key: str = Field(min_length=1, max_length=255)
    external_id: str = Field(min_length=1, max_length=255)
    credentials: list[WorkCredentialInput] = Field(default_factory=list, max_length=16, repr=False)

    @model_validator(mode="after")
    def validate_chat(self) -> "StartWorkRequest":
        chat = CreateChatRequest(chat_name=self.chat_name, users=self.users)
        self.chat_name = chat.chat_name
        return self
