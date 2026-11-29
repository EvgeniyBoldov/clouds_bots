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

import json
import logging
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Older llama.cpp grammar parsers reject repetitions at and above this bound.
_GRAMMAR_REPETITION_THRESHOLD = 2000
_SCHEMA_MAPS = ("$defs", "definitions", "properties", "patternProperties", "dependentSchemas")
_SCHEMA_CHILDREN = (
    "items", "additionalItems", "additionalProperties", "propertyNames", "then", "else",
    "anyOf", "allOf", "prefixItems", "unevaluatedItems", "unevaluatedProperties",
)
_PRESERVED_BRANCHES = ("not", "oneOf", "if", "contains")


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
    """Ported from model_connector_profiles.py: Bearer by default, LiteLLM uses a custom header."""
    if not api_key:
        return {}
    config = extra_config or {}
    header_name = config.get("auth_header_name")
    scheme = str(config.get("auth_scheme") or "bearer").lower()
    if connector == "litellm_http" and not header_name:
        return {"x-litellm-api-key": api_key}
    if header_name:
        return {str(header_name): api_key if scheme == "raw" else f"Bearer {api_key}"}
    return {"Authorization": f"Bearer {api_key}"}


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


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
        connector: str | None = None,
        extra_config: Mapping[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.connector = connector
        self._secrets = (api_key,) if api_key else ()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            **build_model_auth_headers(connector, api_key, extra_config=extra_config),
        }
        self._client = httpx.AsyncClient(
            timeout=timeout, verify=verify_tls, headers=headers, transport=transport,
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.model)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def chat(
        self,
        messages: list[Mapping[str, str]],
        *,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict:
        """Send a chat completion request and return the portal's normalized response shape."""
        if not self.configured:
            raise LLMNotConfiguredError("Set GATEWAY_AGENT_LLM_BASE_URL and GATEWAY_AGENT_LLM_MODEL")
        request: dict[str, Any] = {
            "model": self.model,
            "messages": [dict(message) for message in messages],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        request.update(params or {})
        url = f"{self.base_url}/chat/completions"
        logger.info("LLM request model=%s messages=%d timeout_s=%s", self.model, len(messages), timeout or self.timeout)
        try:
            response = await self._client.post(url, json=request, timeout=timeout or self.timeout)
        except httpx.TimeoutException as exc:
            raise self._normalize(exc) from exc
        except httpx.RequestError as exc:
            raise self._normalize(exc) from exc
        if response.status_code >= 400:
            raise self._normalize(response)
        try:
            payload = response.json()
        except ValueError as exc:
            raise self._normalize(ValueError("LLM provider returned a non-JSON payload")) from exc
        try:
            choice = payload["choices"][0]["message"]
            content = choice.get("content") or ""
            tool_calls = choice.get("tool_calls") or []
            finish_reason = payload["choices"][0].get("finish_reason")
        except (KeyError, IndexError, TypeError) as exc:
            raise self._normalize(ValueError("LLM provider response has no choices")) from exc
        usage = payload.get("usage") or {}
        logger.info(
            "LLM response model=%s finish_reason=%s tokens=%s",
            payload.get("model", self.model), finish_reason, usage.get("total_tokens", 0),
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

    def _normalize(self, exc: Exception) -> LLMProviderError:
        """Classify with the configured key redacted from any provider diagnostic."""
        return self.normalize_error(exc, secrets=self._secrets)

    async def structured(
        self, messages: list[Mapping[str, str]], schema: Mapping[str, Any], *, name: str = "response",
    ) -> dict:
        """Return one JSON object conforming to ``schema``.

        Mirrors the portal's structured call: ``json_schema`` first, then ``json_object``
        when the provider rejects the structured mode, then plain JSON parsing.
        """
        response_format: dict[str, Any] | None = {
            "type": "json_schema",
            "json_schema": {"name": name, "schema": project_provider_schema(dict(schema)), "strict": False},
        }
        try:
            response = await self.chat(messages, params={"response_format": response_format})
        except LLMProviderError as exc:
            if exc.code is not LLMErrorCode.STRUCTURED_OUTPUT_UNSUPPORTED:
                raise
            logger.info("LLM rejected json_schema mode; retrying with json_object")
            response = await self.chat(messages, params={"response_format": {"type": "json_object"}})
        try:
            return parse_json_object(response["content"])
        except (ValueError, TypeError) as exc:
            raise LLMOutputError(
                "LLM returned content that is not a JSON object", content=response["content"],
            ) from exc

    @classmethod
    def normalize_error(cls, exc: Exception, *, secrets: tuple[str, ...] = ()) -> LLMProviderError:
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
        provider_message = str(error_body.get("message") or "")
        text = f"{exc} {provider_code or ''} {provider_message} {body_text}".lower()
        retry_after_ms: int | None = None
        retry_after = headers.get("retry-after") if headers is not None else None
        if retry_after:
            try:
                retry_after_ms = max(0, int(float(retry_after) * 1000))
            except (TypeError, ValueError):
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
        elif "connection" in text or "connect" in text or "reset" in text:
            code, safe, retryable = LLMErrorCode.CONNECTION, "LLM provider connection failed", True
        else:
            code, safe, retryable = LLMErrorCode.UNKNOWN, "LLM request failed", True
        if not retryable:
            retry_after_ms = None

        def diagnostic(value: Any, limit: int) -> str | None:
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                return None
            return _redact(str(value), secrets)[:limit] or None

        return LLMProviderError(
            code=code, safe_message=safe, retryable=retryable, status_code=status_code,
            provider_type=type(exc).__name__, provider_code=diagnostic(provider_code, 200),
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
