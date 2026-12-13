"""LLM connection registry, probing and error rendering for agents."""
from __future__ import annotations

import asyncio
import time

from .agent_common import logger
from .agent_passes import AgentDecision
from .config import settings
from .llm_client import (
    LLMErrorCode,
    LLMNotConfiguredError,
    LLMOutputError,
    LLMProviderError,
    OpenAICompatibleLLM,
)
from .models import AgentLLM


def describe_error(exc: Exception) -> str:
    if isinstance(exc, LLMProviderError):
        status = f" HTTP {exc.status_code}." if exc.status_code is not None else ""
        return f"{exc.safe_message} [{exc.code}]{status} {exc.provider_message or ''}".strip()[:2000]
    if isinstance(exc, (LLMOutputError, LLMNotConfiguredError)):
        return str(exc)[:2000]
    return f"{type(exc).__name__}: {exc}"[:2000]


LLM_CONNECTORS = {"openai_http": "OpenAI-совместимый", "litellm_http": "LiteLLM"}


def make_llm(record: AgentLLM) -> OpenAICompatibleLLM:
    if record.connector not in LLM_CONNECTORS:
        raise LLMNotConfiguredError("Неизвестный тип LLM-подключения.")
    if record.auth_scheme not in (None, "raw", "bearer"):
        raise LLMNotConfiguredError("Неизвестная схема авторизации LLM-подключения.")
    if not 1 <= record.timeout_seconds <= 600:
        raise LLMNotConfiguredError("Таймаут LLM-подключения должен быть от 1 до 600 секунд.")
    skip_verification = settings.agent_llm_verify_tls is False
    return OpenAICompatibleLLM(
        base_url=record.base_url, api_key=record.api_key or "", model=record.model,
        connector=record.connector, timeout=record.timeout_seconds,
        verify_tls=record.verify_tls and not skip_verification,
        ca_bundle="" if skip_verification else (record.ca_bundle or ""),
        max_tokens=settings.agent_llm_max_tokens, temperature=settings.agent_llm_temperature,
        extra_config={"auth_header_name": record.auth_header_name, "auth_scheme": record.auth_scheme},
    )


async def check_llm(record: AgentLLM) -> dict:
    """Probe the structured output contract used by the agent runtime."""
    started = time.monotonic()

    def latency() -> int:
        return int((time.monotonic() - started) * 1000)

    try:
        client = make_llm(record)
    except LLMNotConfiguredError as exc:
        return {"status": "unavailable", "latency_ms": latency(), "error": str(exc)}

    try:
        max_retries = settings.agent_llm_check_max_retries
        for attempt in range(max_retries + 1):
            try:
                async with asyncio.timeout(client.timeout):
                    response, model = await client.structured_with_model(
                        [{"role": "user", "content": 'Return one JSON object {"message":"ok"}.'}],
                        AgentDecision.model_json_schema(),
                        log_context={"llm_id": record.id, "check_attempt": attempt + 1},
                    )
                    AgentDecision.model_validate(response)
            except TimeoutError:
                error = LLMProviderError(LLMErrorCode.TIMEOUT, "LLM provider timed out", retryable=True)
            except LLMNotConfiguredError as exc:
                return {"status": "unavailable", "latency_ms": latency(), "error": str(exc)}
            except LLMProviderError as exc:
                if exc.code is LLMErrorCode.RATE_LIMITED:
                    return {"status": "degraded", "latency_ms": latency(), "warning": exc.safe_message}
                error = exc
            except (LLMOutputError, ValueError):
                error = LLMProviderError(
                    LLMErrorCode.UPSTREAM, "LLM provider returned an invalid structured agent decision",
                    retryable=True,
                )
            else:
                return {"status": "healthy", "latency_ms": latency(), "model": model}

            if not error.retryable or attempt == max_retries:
                return {"status": "unavailable", "latency_ms": latency(), "error": describe_error(error)}
            logger.warning("LLM connection %s check attempt %d failed: %s", record.id, attempt + 1, error.code)
            retry_after = min((error.retry_after_ms or 0) / 1000, 30)
            await asyncio.sleep(max(retry_after, min(2 ** attempt, 10)))
    finally:
        await client.aclose()


class LLMRegistry:
    """One cached client per saved model connection.

    The record is re-read on every pass so an edited connection replaces its client
    without a restart; the fingerprint keeps unchanged connections reused.
    """

    def __init__(self, session_factory) -> None:
        self.session_factory = session_factory
        self._clients: dict[int, tuple[tuple, OpenAICompatibleLLM]] = {}

    @staticmethod
    def _fingerprint(record: AgentLLM) -> tuple:
        return (
            record.connector, record.base_url, record.model, record.api_key, record.auth_header_name,
            record.auth_scheme, record.timeout_seconds, record.verify_tls, record.ca_bundle,
            settings.agent_llm_verify_tls,
        )

    async def client_for(self, llm_id: int | None) -> OpenAICompatibleLLM:
        if llm_id is None:
            raise LLMNotConfiguredError("Выберите LLM-подключение в настройках агента.")
        async with self.session_factory() as session:
            record = await session.get(AgentLLM, llm_id)
        if record is None:
            raise LLMNotConfiguredError(f"LLM-подключение {llm_id} не найдено. Выберите подключение в настройках агента.")
        fingerprint = self._fingerprint(record)
        cached = self._clients.get(llm_id)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
        client = make_llm(record)
        if cached is not None:
            await cached[1].aclose()
        self._clients[llm_id] = (fingerprint, client)
        return client

    async def aclose(self) -> None:
        for _, client in self._clients.values():
            await client.aclose()
        self._clients.clear()
