"""OpenAI-compatible LLM connector ported from ML Portal (Почемучка).

Source version: ml-portal commit a648212f60dca92674933619941c1fddfa507a74 (v1.0.0-633):

* ``apps/api/src/app/adapters/impl/openai_compatible_llm.py``
* ``apps/api/src/app/adapters/impl/llm_schema.py``
* ``apps/api/src/app/runtime/llm/structured.py``
* ``apps/api/src/app/services/model_connector_profiles.py``

Kept compatible: the request shape (``POST {base_url}/chat/completions``), the
``response_format`` ``json_schema`` envelope with a ``json_object`` fallback, the
``chat()`` return shape, the ``LLMErrorCode`` values, the error classification
markers and ``Retry-After`` handling.

Deliberately different: plain ``httpx`` instead of the ``openai`` SDK, a fixed
output token cap instead of a tiktoken based context allocation, and retries
with a bounded number of attempts and exponential backoff owned by the caller.
"""
from __future__ import annotations

import asyncio
import errno
import json
import logging
import re
import socket
import ssl
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic
from typing import Any
from uuid import uuid4

import httpx

from . import metrics
from .http_activity import observe_http

logger = logging.getLogger(__name__)

# Older llama.cpp grammar parsers reject repetitions at and above this bound.
_GRAMMAR_REPETITION_THRESHOLD = 2000
_SCHEMA_MAPS = ("$defs", "definitions", "properties", "patternProperties", "dependentSchemas")
_SCHEMA_CHILDREN = (
    "items", "additionalItems", "additionalProperties", "propertyNames", "then", "else",
    "anyOf", "allOf", "prefixItems", "unevaluatedItems", "unevaluatedProperties",
)
_PRESERVED_BRANCHES = ("not", "oneOf", "if", "contains")
_CHAT_PATH = b"/chat/completions"


class LLMErrorCode(StrEnum):
    TIMEOUT = "llm_timeout"
    CANCELLED = "llm_cancelled"
    CONNECTION = "llm_connection"
    AUTHENTICATION = "llm_authentication"
    AUTHORIZATION = "llm_authorization"
    MODEL_NOT_FOUND = "llm_model_not_found"
    RATE_LIMITED = "llm_rate_limited"
    REQUEST_TOO_LARGE = "llm_request_too_large"
    CALL_LIMIT_EXCEEDED = "llm_call_limit_exceeded"
    INVALID_REQUEST = "llm_invalid_request"
    UPSTREAM = "llm_upstream"
    TOOL_CALLING_UNSUPPORTED = "llm_tool_calling_unsupported"
    STRUCTURED_OUTPUT_UNSUPPORTED = "llm_structured_output_unsupported"
    UNKNOWN = "llm_unknown"


@dataclass(frozen=True)
class LLMProviderError(RuntimeError):
    """A classified transport or provider failure; ``safe_message`` never contains prompt text."""

    code: LLMErrorCode
    safe_message: str
    retryable: bool
    status_code: int | None = None
    provider_type: str | None = None
    provider_code: str | None = None
    retry_after_ms: int | None = None
    provider_message: str | None = None
    provider_param: str | None = None

    def __str__(self) -> str:
        return f"{self.safe_message} ({self.code})"

    def diagnostics(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.safe_message,
            "retryable": self.retryable,
            "status_code": self.status_code,
            "provider_type": self.provider_type,
            "provider_code": self.provider_code,
            "retry_after_ms": self.retry_after_ms,
            "provider_message": self.provider_message,
            "provider_param": self.provider_param,
        }


class LLMOutputError(RuntimeError):
    """The provider answered, but the content is not a JSON object for the expected schema."""

    def __init__(self, message: str, *, content: str | None = None) -> None:
        super().__init__(message)
        self.content = content


class LLMNotConfiguredError(RuntimeError):
    """The LLM endpoint or model is not configured."""


def project_provider_schema(schema: dict[str, Any] | bool) -> dict[str, Any] | bool:
    """Omit unsupported grammar bounds when local validation owns the contract (llm_schema.py)."""
    if isinstance(schema, bool):
        return schema

    projected = deepcopy(schema)
    pending: list[tuple[object, bool]] = [(projected, False)]
    while pending:
        node, preserve = pending.pop()
        if isinstance(node, list):
            pending.extend((child, preserve) for child in node)
            continue
        if not isinstance(node, dict):
            continue
        # Changing a definition referenced from a preserved branch can still
        # change which instances match that branch.
        if preserve and any(key in node for key in ("$ref", "$dynamicRef", "$recursiveRef")):
            return schema
        length = node.get("maxLength")
        if not preserve and type(length) is int and length >= _GRAMMAR_REPETITION_THRESHOLD:
            del node["maxLength"]
        for key in _SCHEMA_MAPS:
            children = node.get(key)
            if isinstance(children, dict):
                pending.extend((child, preserve) for child in children.values())
        pending.extend((node[key], preserve) for key in _SCHEMA_CHILDREN if key in node)
        pending.extend((node[key], True) for key in _PRESERVED_BRANCHES if key in node)
    return projected


def build_model_auth_headers(
    connector: str | None, api_key: str | None, *, extra_config: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Resolve the header and scheme using the ML Portal connector profile."""
    if not api_key:
        return {}
    if (connector or "").strip().lower() == "litellm_http":
        # The portal's LiteLLM profile sends the raw key in a dedicated header.
        key = re.sub(r"^bearer[ \t]+", "", api_key.lstrip(), flags=re.IGNORECASE).strip()
        return {"x-litellm-api-key": key} if key else {}

    config = extra_config or {}
    header_name = str(config.get("auth_header_name") or "").strip() or "Authorization"
    scheme = str(config.get("auth_scheme") or "").strip().lower()
    if not scheme:
        scheme = "bearer" if header_name.lower() == "authorization" else "raw"
    return {header_name: f"Bearer {api_key}" if scheme == "bearer" else api_key}


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def _connection_diagnostic(exc: Exception | httpx.Response) -> tuple[str | None, str | None]:
    if isinstance(exc, httpx.ProxyError):
        return "proxy_error", "Could not connect through the HTTP proxy."
    if not isinstance(exc, httpx.ConnectError):
        return None, None

    cause: BaseException | None = exc.__cause__
    while cause is not None:
        if isinstance(cause, socket.gaierror):
            return "dns_resolution", "Could not resolve the LLM endpoint hostname."
        if isinstance(cause, ssl.SSLCertVerificationError):
            return "tls_certificate", "Could not verify the LLM endpoint TLS certificate."
        if isinstance(cause, ssl.SSLError):
            return "tls_handshake", "TLS handshake with the LLM endpoint failed."
        if isinstance(cause, OSError):
            code = errno.errorcode.get(cause.errno)
            if code is not None:
                return code, f"Connection to the LLM endpoint failed ({code})."
        cause = cause.__cause__
    # Depending on the transport, HTTPX may keep only the OpenSSL error text.
    if "CERTIFICATE_VERIFY_FAILED" in str(exc):
        return "tls_certificate", "Could not verify the LLM endpoint TLS certificate."
    return None, None


def _transport_error_text(exc: Exception, secrets: tuple[str, ...]) -> str | None:
    if not isinstance(exc, httpx.TransportError) or isinstance(exc, httpx.LocalProtocolError):
        return None
    details = []
    cause: BaseException | None = exc
    for _ in range(4):
        if cause is None:
            break
        message = _redact(str(cause), secrets)
        message = re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s]+@", r"\1***@", message)
        details.append(f"{type(cause).__name__}: {message[:400]}" if message else type(cause).__name__)
        cause = cause.__cause__
    return " <- ".join(details)


def parse_json_object(content: str) -> dict:
    """Parse a JSON object from model content, tolerating markdown fences and leading prose."""
    text = content.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    try:
        value = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise
        value = json.loads(text[start:end + 1])
    if not isinstance(value, dict):
        raise TypeError("LLM content is not a JSON object")
    return value


class OpenAICompatibleLLM:
    """Chat-completions client for one configured OpenAI-compatible endpoint."""

    provider = "openai_compatible"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model: str,
        timeout: float = 60.0,
        max_tokens: int = 2048,
        temperature: float = 0.2,
        verify_tls: bool = True,
        ca_bundle: str = "",
        connector: str | None = None,
        extra_config: Mapping[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self.model = model
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.connector = connector
        self._tls_verification = "custom_ca" if ca_bundle.strip() else verify_tls
        self._auth_headers = build_model_auth_headers(connector, api_key, extra_config=extra_config)
        self._secrets = tuple(dict.fromkeys(
            secret for secret in (api_key, self._auth_headers.get("x-litellm-api-key")) if secret
        ))
        self._client: httpx.AsyncClient | None = None
        self._init_error: str | None = None
        verify: bool | ssl.SSLContext = verify_tls
        if ca_bundle := ca_bundle.strip():
            try:
                verify = ssl.create_default_context(cadata=ca_bundle)
            except (OSError, ValueError):
                logger.exception("Не удалось загрузить PEM-сертификаты для LLM-подключения.")
                self._init_error = "Некорректный PEM-сертификат в настройках LLM-подключения."
                return
        self._client = httpx.AsyncClient(
            timeout=timeout, verify=verify, trust_env=False,
            headers={"Accept": "application/json"}, transport=transport,
        )

    @property
    def configured(self) -> bool:
        """True only when the client can actually send a request."""
        return self._client is not None and bool(self.base_url and self.model)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def chat(
        self,
        messages: list[Mapping[str, str]],
        *,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        log_context: Mapping[str, int | None] | None = None,
    ) -> dict:
        """Send a chat completion request and return the portal's normalized response shape."""
        if self._client is None:
            logger.debug("LLM configuration error context=%r base_url=%r invalid_ca_bundle=True",
                         log_context, self.base_url)
            raise LLMNotConfiguredError(
                self._init_error or "Некорректный PEM-сертификат в настройках LLM-подключения."
            )
        if not self.configured:
            logger.debug("LLM configuration error context=%r base_url=%r model=%r",
                         log_context, self.base_url, self.model)
            raise LLMNotConfiguredError("Укажите адрес API и модель в настройках LLM-подключения.")
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [dict(message) for message in messages],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        body.update(params or {})
        timeout_s = timeout or self.timeout
        response_format = body.get("response_format")
        mode = response_format.get("type") if isinstance(response_format, Mapping) else None
        started = monotonic()
        endpoint = None
        response = None
        stage = "build"
        exchange_id = uuid4().hex if logger.isEnabledFor(logging.DEBUG) else None
        try:
            url = httpx.URL(self.base_url)
            if (url.scheme not in {"http", "https"} or not url.host
                    or url.userinfo or url.query or url.fragment):
                raise LLMProviderError(LLMErrorCode.INVALID_REQUEST, "Invalid LLM base URL", False)
            url = url.copy_with(query=None, fragment=None)
            path = url.raw_path.rstrip(b"/")
            if not path.endswith(_CHAT_PATH):
                path += _CHAT_PATH
            url = url.copy_with(raw_path=path)
            endpoint = _redact(str(url), self._secrets)
            auth_header, auth_value = next(iter(self._auth_headers.items()), (None, ""))
            if re.search(r"[\x00-\x1f\x7f]", auth_value):
                raise LLMProviderError(LLMErrorCode.INVALID_REQUEST, "Invalid LLM authentication header value", False)
            request = self._client.build_request("POST", url, headers=self._auth_headers, json=body, timeout=timeout_s)
            if exchange_id is not None:
                logger.debug(
                    "LLM HTTP request exchange_id=%s context=%r method=%s url=%r connector=%r "
                    "timeout=%r verify_tls=%r trust_env=False bytes=%d",
                    exchange_id, log_context, request.method, str(request.url), self.connector,
                    request.extensions.get("timeout"), self._tls_verification,
                    len(request.content),
                )
            logger.info(
                "LLM request method=POST endpoint=%r connector=%s model=%r auth_header=%r "
                "auth_scheme=%s messages=%d bytes=%d response_format=%r max_tokens=%s timeout_s=%s",
                endpoint, self.connector or "openai_http", _redact(str(body["model"]), self._secrets),
                auth_header, ("bearer" if auth_value.startswith("Bearer ") else "raw") if auth_header else None,
                len(messages), len(request.content), mode, body.get("max_tokens"), timeout_s,
            )
            stage = "send"
            response = await observe_http(
                "llm", request.method, "/chat/completions", self._client.send(request),
                **(log_context or {}),
            )
            if exchange_id is not None:
                logger.debug(
                    "LLM HTTP response exchange_id=%s context=%r status=%d reason=%r http_version=%r "
                    "elapsed_ms=%d bytes=%d",
                    exchange_id, log_context, response.status_code, response.reason_phrase, response.http_version,
                    int((monotonic() - started) * 1000), len(response.content),
                )
            stage = "status"
            if not response.is_success:
                raise self.normalize_error(response, secrets=self._secrets)
            stage = "decode"
            payload, content, tool_calls, finish_reason, usage = self._decode_response(response)
        except asyncio.CancelledError:
            logger.debug("LLM HTTP exchange cancelled exchange_id=%s context=%r stage=%s",
                         exchange_id, log_context, stage, exc_info=True)
            logger.warning("LLM request cancelled endpoint=%r stage=%s elapsed_ms=%d",
                           endpoint, stage, int((monotonic() - started) * 1000))
            raise
        except (LLMProviderError, httpx.RequestError, httpx.InvalidURL, TypeError, ValueError) as exc:
            if exchange_id is not None:
                logger.debug(
                    "LLM HTTP exchange failed exchange_id=%s context=%r stage=%s error_type=%s",
                    exchange_id, log_context, stage, type(exc).__name__,
                )
            if stage == "build" and not isinstance(exc, LLMProviderError):
                error = LLMProviderError(LLMErrorCode.INVALID_REQUEST, "Could not build LLM request", False,
                                         provider_type=type(exc).__name__)
            else:
                error = self.normalize_error(exc, secrets=self._secrets)
            headers = response.headers if response is not None else {}
            logger.warning(
                "LLM request failed endpoint=%r connector=%s model=%r stage=%s status=%s "
                "code=%s reason=%r provider_type=%r provider_code=%r provider_param=%r "
                "content_type=%r request_id=%r elapsed_ms=%d retryable=%s retry_after_ms=%s transport_error=%r",
                endpoint, self.connector or "openai_http", _redact(str(body["model"]), self._secrets),
                stage, error.status_code, error.code, error.safe_message, error.provider_type,
                error.provider_code, error.provider_param, headers.get("content-type", "").split(";")[0][:100],
                _redact(headers.get("x-request-id") or headers.get("x-litellm-call-id") or "", self._secrets)[:200],
                int((monotonic() - started) * 1000), error.retryable, error.retry_after_ms,
                _transport_error_text(exc, self._secrets) if stage == "send" else None,
            )
            if error is exc:
                metrics.llm_error(error.code)
                raise
            metrics.llm_error(error.code)
            raise error from None
        logger.info(
            "LLM response endpoint=%r status=%d finish_reason=%r tokens=%s elapsed_ms=%d",
            endpoint, response.status_code, finish_reason, usage.get("total_tokens", 0),
            int((monotonic() - started) * 1000),
        )
        return {
            "content": content,
            "model": payload.get("model", self.model),
            "usage": usage,
            "finish_reason": finish_reason,
            "tool_calls": tool_calls,
            "choices": [{
                "message": {"role": "assistant", "content": content, "tool_calls": tool_calls},
                "finish_reason": finish_reason,
            }],
        }

    def _decode_response(self, response: httpx.Response) -> tuple[dict, str, list, str | None, dict]:
        try:
            payload = response.json()
        except ValueError:
            raise LLMProviderError(LLMErrorCode.UPSTREAM, "LLM provider returned a non-JSON response", True,
                                   status_code=response.status_code) from None
        if isinstance(payload, dict) and payload.get("error"):
            raise self.normalize_error(response, secrets=self._secrets)
        try:
            choice = payload["choices"][0]
            message = choice["message"]
            content = message.get("content") or ""
            tool_calls = message.get("tool_calls") or []
            usage = payload.get("usage") or {}
            if not isinstance(content, str) or not isinstance(tool_calls, list) or not isinstance(usage, dict):
                raise TypeError
            return payload, content, tool_calls, choice.get("finish_reason"), usage
        except (KeyError, IndexError, TypeError, AttributeError):
            raise LLMProviderError(LLMErrorCode.UPSTREAM, "LLM provider returned no valid completion choice", True,
                                   status_code=response.status_code) from None

    async def structured(
        self, messages: list[Mapping[str, str]], schema: Mapping[str, Any], *, name: str = "response",
        log_context: Mapping[str, int | None] | None = None,
    ) -> dict:
        """Return one JSON object. The caller validates its application schema."""
        decision, _ = await self.structured_with_model(messages, schema, name=name, log_context=log_context)
        return decision

    async def structured_with_model(
        self, messages: list[Mapping[str, str]], schema: Mapping[str, Any], *, name: str = "response",
        log_context: Mapping[str, int | None] | None = None,
    ) -> tuple[dict, str]:
        """Try json_schema and json_object within the same deadline."""
        response_format: dict[str, Any] | None = {
            "type": "json_schema",
            "json_schema": {"name": name, "schema": project_provider_schema(dict(schema)), "strict": False},
        }
        try:
            async with asyncio.timeout(self.timeout):
                try:
                    response = await self.chat(
                        messages, params={"response_format": response_format}, log_context=log_context,
                    )
                except LLMProviderError as exc:
                    if exc.code is not LLMErrorCode.STRUCTURED_OUTPUT_UNSUPPORTED:
                        raise
                    logger.info("LLM rejected json_schema mode; retrying with json_object")
                    response = await self.chat(
                        messages, params={"response_format": {"type": "json_object"}}, log_context=log_context,
                    )
        except TimeoutError as exc:
            metrics.llm_error(LLMErrorCode.TIMEOUT)
            raise self.normalize_error(exc, secrets=self._secrets) from None
        try:
            model = response.get("model")
            return parse_json_object(response["content"]), model if isinstance(model, str) and model else self.model
        except (ValueError, TypeError) as exc:
            logger.warning("LLM structured response could not be parsed model=%r finish_reason=%r error_type=%s",
                           self.model, response["finish_reason"], type(exc).__name__)
            metrics.llm_error("output")
            raise LLMOutputError(
                "LLM returned content that is not a JSON object", content=response["content"],
            ) from exc

    @classmethod
    def normalize_error(cls, exc: Exception | httpx.Response, *, secrets: tuple[str, ...] = ()) -> LLMProviderError:
        """Classify a transport failure or HTTP error response into an ``LLMProviderError``."""
        if isinstance(exc, LLMProviderError):
            return exc
        response = exc if isinstance(exc, httpx.Response) else getattr(exc, "response", None)
        status_code: int | None = None
        body_text = ""
        error_body: dict[str, Any] = {}
        headers: Mapping[str, str] | None = None
        if isinstance(response, httpx.Response):
            status_code = response.status_code
            headers = response.headers
            body_text = response.text
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                error = payload.get("error")
                error_body = error if isinstance(error, dict) else payload
        provider_code = str(error_body.get("code") or error_body.get("type") or "").strip() or None
        provider_message = str(error_body.get("message") or error_body.get("detail") or error_body.get("error") or "")
        text = f"{exc} {provider_code or ''} {provider_message} {body_text}".lower()
        retry_after_ms: int | None = None
        retry_after = headers.get("retry-after") if headers is not None else None
        if retry_after:
            try:
                retry_after_ms = max(0, int(float(retry_after) * 1000))
            except (TypeError, ValueError, OverflowError):
                retry_after_ms = None
        if retry_after_ms is None:
            retry_match = re.search(r"try again in\s+([0-9]+(?:\.[0-9]+)?)s", text)
            if retry_match:
                retry_after_ms = max(0, int(float(retry_match.group(1)) * 1000))

        schema_grammar_rejected = status_code == 400 and "failed to parse grammar" in text
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or (status_code is None and "timeout" in text):
            code, safe, retryable = LLMErrorCode.TIMEOUT, "LLM provider timed out", True
        elif status_code == 401:
            code, safe, retryable = LLMErrorCode.AUTHENTICATION, "LLM authentication failed", False
        elif status_code == 403:
            code, safe, retryable = LLMErrorCode.AUTHORIZATION, "LLM access was denied", False
        elif status_code == 404:
            code, safe, retryable = LLMErrorCode.MODEL_NOT_FOUND, "LLM model was not found", False
        elif status_code == 408:
            code, safe, retryable = LLMErrorCode.TIMEOUT, "LLM provider timed out", True
        elif status_code is not None and 300 <= status_code < 400:
            code, safe, retryable = LLMErrorCode.INVALID_REQUEST, "LLM provider redirected the request", False
        elif status_code is not None and status_code >= 500:
            code, safe, retryable = LLMErrorCode.UPSTREAM, "LLM provider is unavailable", True
        elif status_code == 429 or any(marker in text for marker in ("rate_limit_exceeded", "rate limit reached", "tokens per minute")):
            code, safe, retryable = LLMErrorCode.RATE_LIMITED, "LLM provider rate limit reached", True
        elif status_code == 413 or any(marker in text for marker in ("context_length_exceeded", "maximum context length", "request too large")):
            code, safe, retryable = LLMErrorCode.REQUEST_TOO_LARGE, "LLM request exceeds provider limits", False
        elif any(marker in text for marker in (
            "tool calling is not supported", "tool_calls are not supported", "does not support tool calling",
            "unsupported tool calling", "does not support tools", "tools are not supported",
        )):
            code, safe, retryable = LLMErrorCode.TOOL_CALLING_UNSUPPORTED, "LLM does not support native tool calling", False
        elif schema_grammar_rejected or "json_validate_failed" in text or (
            cls._structured_mode_rejected(text) and not any(marker in text for marker in ("invalid schema", "invalid json_schema", "invalid json schema"))
        ):
            code, safe, retryable = LLMErrorCode.STRUCTURED_OUTPUT_UNSUPPORTED, "LLM structured output mode was rejected", False
        elif status_code is not None and 400 <= status_code < 500:
            code, safe, retryable = LLMErrorCode.INVALID_REQUEST, "LLM rejected the request", False
        elif status_code is not None and 200 <= status_code < 300:
            code, safe, retryable = LLMErrorCode.UPSTREAM, "LLM provider returned an error in a successful HTTP response", True
        elif isinstance(exc, (httpx.LocalProtocolError, httpx.UnsupportedProtocol)):
            code, safe, retryable = LLMErrorCode.INVALID_REQUEST, "Invalid LLM HTTP request", False
        elif isinstance(exc, httpx.TransportError) or "connection" in text or "connect" in text or "reset" in text:
            code, safe, retryable = LLMErrorCode.CONNECTION, "LLM provider connection failed", True
        else:
            code, safe, retryable = LLMErrorCode.UNKNOWN, "LLM request failed", True
        if not retryable:
            retry_after_ms = None
        if code is LLMErrorCode.CONNECTION and status_code is None:
            provider_code, provider_message = _connection_diagnostic(exc)

        def diagnostic(value: Any, limit: int) -> str | None:
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                return None
            return _redact(str(value), secrets)[:limit] or None

        return LLMProviderError(
            code=code, safe_message=safe, retryable=retryable, status_code=status_code,
            provider_type=diagnostic(error_body.get("type"), 200) or type(exc).__name__,
            provider_code=diagnostic(provider_code, 200),
            retry_after_ms=retry_after_ms, provider_message=diagnostic(provider_message, 2000) or diagnostic(body_text, 500),
            provider_param=diagnostic(error_body.get("param"), 200),
        )

    @staticmethod
    def _structured_mode_rejected(text: str) -> bool:
        cleaned = re.sub(r"[\s\"'`:=]+", " ", text.lower())
        mode = r"(?:response_format|json_schema|structured output)"
        return re.search(
            rf"{mode}\s+(?:(?:mode|type|format)\s+)?(?:is\s+|are\s+)?(?:not supported|unsupported)\b"
            rf"|(?:does not support|unsupported)\s+(?:(?:parameter|value|format|mode)\s+)?{mode}\b",
            cleaned,
        ) is not None
