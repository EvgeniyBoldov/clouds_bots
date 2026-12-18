import base64
import binascii
import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal, Protocol

import httpx
from pybotx import BubbleMarkup

from . import http_clients
from .config import settings
from .models import InternalBot
from .http_activity import observe_http

if TYPE_CHECKING:
    from .models import NotificationIntegration

ExternalAuthType = Literal["none", "bearer", "api_key", "token", "basic"]
ExternalProtocol = Literal["rest", "a2a"]
EXTERNAL_SLUG_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
A2A_SOURCE_PART = r"[a-z0-9][a-z0-9_-]{0,47}"
A2A_SOURCE_PATTERN = rf"^{A2A_SOURCE_PART}(:{A2A_SOURCE_PART})?$"
_AUTHORIZATION_SCHEMES = {"bearer": "Bearer", "token": "Token", "basic": "Basic"}
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}")
_RESERVED_HEADERS = {
    "accept", "cache-control", "connection", "content-encoding", "content-length", "content-type", "cookie",
    "expect", "host", "keep-alive", "proxy-authorization", "proxy-connection", "te", "trailer",
    "transfer-encoding", "upgrade", "x-assignment-connector",
}
# Outbound timeout for a configured REST/A2A route. Kept as a module constant
# with the historical value; A2A and BotX clients carry their own timeouts.
_EXTERNAL_REQUEST_TIMEOUT_SECONDS = 10.0


def encode_basic_credentials(value: str) -> str:
    """Accept user:password and existing Base64 credentials."""
    if ":" in value:
        username, _, _ = value.partition(":")
        if username and all(ord(char) >= 32 and ord(char) != 127 for char in value):
            return base64.b64encode(value.encode("utf-8")).decode("ascii")
    else:
        try:
            decoded = base64.b64decode(value, validate=True)
            username, separator, _ = decoded.partition(b":")
            if username and separator and all(char >= 32 and char != 127 for char in decoded):
                return value
        except (ValueError, binascii.Error):
            pass
    raise ValueError("Для Basic укажите логин:пароль или готовое значение Base64.")


def api_key_header(name: str | None) -> str:
    if name is None:
        return "X-API-Key"
    if not _HEADER_NAME.fullmatch(name) or name.lower() in _RESERVED_HEADERS:
        raise ValueError("Укажите допустимое имя заголовка для API-ключа, например X-API-Key.")
    return name


@dataclass(frozen=True)
class ExternalSystem:
    id: int
    name: str
    url: str
    auth_type: ExternalAuthType
    _token: str | None = field(repr=False)
    slug: str | None = None
    protocol: ExternalProtocol | None = None
    verify_tls: bool = True
    source: str | None = None
    a2a_confirmation_enabled: bool = False
    a2a_input_enabled: bool = False
    auth_header_name: str | None = None

    @property
    def token(self) -> str | None:
        """Read-only accessor so callers do not reach into the private field."""
        return self._token

    @classmethod
    def from_record(
        cls,
        record: "NotificationIntegration",
        *,
        url: str | None = None,
        source: str | None = None,
    ) -> "ExternalSystem | None":
        """Build a connection from a saved integration, or None without a URL.

        This is the single mapper from ``NotificationIntegration`` rows; keep
        every field wired here so dispatchers, workers and connection checks
        cannot drift apart.
        """
        endpoint = record.outbound_url if url is None else url
        if not endpoint:
            return None
        return cls(
            record.id,
            record.name,
            endpoint,
            "none",
            None,
            record.slug,
            record.protocol,
            verify_tls=record.verify_tls,
            source=source,
        )

    @property
    def effective_verify_tls(self) -> bool:
        return self.verify_tls and not settings.skip_external_tls_verification

    def matches(self, slug: str, protocol: ExternalProtocol) -> bool:
        return (
            self.slug == slug and self.protocol == protocol and bool(self.url)
            and (self.auth_type == "none" or bool(self._token))
        )

    def auth_headers(self) -> dict[str, str]:
        if self.auth_type == "none":
            return {}
        if self.auth_type != "api_key" and self.auth_type not in _AUTHORIZATION_SCHEMES:
            raise ValueError("Неизвестный тип авторизации внешней системы.")
        if not self._token:
            raise ValueError("Токен внешней системы отсутствует.")
        if any(not 33 <= ord(char) <= 126 for char in self._token):
            raise ValueError("Учётные данные внешней системы содержат недопустимые символы.")
        if self.auth_type == "api_key":
            return {api_key_header(self.auth_header_name): self._token}
        return {"Authorization": f"{_AUTHORIZATION_SCHEMES[self.auth_type]} {self._token}"}

    def assignment_source(self) -> dict[str, str]:
        if self.source is None:
            raise ValueError("Укажите идентификатор источника в настройках внешней системы.")
        if not re.fullmatch(A2A_SOURCE_PATTERN, self.source):
            raise ValueError("Некорректный идентификатор источника внешней системы.")
        kind, separator, identifier = self.source.partition(":")
        return {"type": kind, "id": identifier} if separator else {"id": kind}

    async def request(
        self,
        method: str,
        *,
        params: httpx.QueryParams | dict | None = None,
        json: object = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Send a request to the configured HTTP or HTTPS endpoint."""
        headers = httpx.Headers(extra_headers)
        headers.update(self.auth_headers())
        url = httpx.URL(self.url)
        if params is not None:
            url = url.copy_merge_params(params)
        client = http_clients.get_client(verify=self.effective_verify_tls, trust_env=False)
        response = await observe_http(
            self.protocol or "rest", method, "Настроенный маршрут API",
            client.request(
                method, url, headers=headers, json=json,
                timeout=_EXTERNAL_REQUEST_TIMEOUT_SECONDS,
            ),
            integration_id=self.id,
        )
        return response.raise_for_status()


@dataclass
class HandlerRequest:
    bot_id: str
    chat_id: str
    chat_type: str
    user_id: str
    message_id: str
    text: str
    command: str | None = None
    metadata: dict = field(default_factory=dict)
    context: list[dict] = field(default_factory=list)
    external_system: ExternalSystem | None = field(default=None, repr=False)
    internal_bot_id: str | None = None
    button_source_id: str | None = None
    button_data: dict = field(default_factory=dict)

    def require_external_system(self) -> ExternalSystem:
        """Return the connection already resolved for a declared command."""
        if self.external_system is None:
            raise RuntimeError("External system was not resolved for this request")
        return self.external_system


@dataclass
class HandlerResult:
    text: str | None = None
    status: str = "completed"
    error: str | None = None
    bubbles: BubbleMarkup | None = None


class MessageHandler(Protocol):
    async def handle(self, request: HandlerRequest) -> HandlerResult: ...


class EchoHandler:
    async def handle(self, request: HandlerRequest) -> HandlerResult:
        return HandlerResult(text=request.text)


class HttpHandler:
    def __init__(self, url: str, token: str = "", timeout: float = 20):
        self.url, self.token, self.timeout = url, token, timeout

    async def handle(self, request: HandlerRequest) -> HandlerResult:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        client = http_clients.get_client(
            verify=not settings.skip_external_tls_verification, trust_env=False,
        )
        response = await client.post(self.url, json={
            "bot_id": request.bot_id, "chat_id": request.chat_id, "chat_type": request.chat_type,
            "user_id": request.user_id, "message_id": request.message_id, "text": request.text,
            "command": request.command, "metadata": request.metadata, "context": request.context,
        }, headers=headers, timeout=self.timeout)
        response.raise_for_status()
        data = response.json()
        return HandlerResult(text=data.get("text"), status=data.get("status", "completed"), error=data.get("error"))


async def bot_connection(session, system, internal_bot_id):
    """Resolve outbound credentials only for the internal bot that owns the request."""
    connection = ExternalSystem.from_record(system) if system else None
    if connection is None:
        return None
    bot = await session.get(InternalBot, internal_bot_id) if internal_bot_id else None
    if bot is None:
        return None
    access = next((item for item in bot.accesses if item.system_id == system.id), None)
    if not access or not access.enabled:
        return None
    return replace(
        connection, auth_type=access.auth_type, _token=access.token,
        auth_header_name=access.auth_header_name,
        source=access.source,
        a2a_confirmation_enabled=bool(bot.a2a_confirmation_enabled),
        a2a_input_enabled=bool(bot.a2a_input_enabled),
    )
