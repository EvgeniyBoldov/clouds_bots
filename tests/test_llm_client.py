import asyncio
import errno
import json
import logging
import socket
import ssl

import httpx
import pytest

from gateway.backend import agent_llm, agents
from gateway.backend.config import Settings
from gateway.backend.llm_client import (
    LLMErrorCode,
    LLMNotConfiguredError,
    LLMOutputError,
    LLMProviderError,
    OpenAICompatibleLLM,
    parse_json_object,
    project_provider_schema,
)
from gateway.backend.models import AgentLLM

SCHEMA = {
    "type": "object",
    "properties": {
        "message": {"type": ["string", "null"], "maxLength": 4000},
        "task": {"type": ["object", "null"], "properties": {"text": {"type": "string", "maxLength": 100}}},
    },
}


def completion(content: str, *, status: int = 200, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, headers=headers, json={
        "model": "served-model", "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"total_tokens": 12},
    })


def make_llm(handler, **kwargs) -> OpenAICompatibleLLM:
    return OpenAICompatibleLLM(
        base_url="https://llm.test/v1", api_key="sk-test-secret", model="test-model",
        transport=httpx.MockTransport(handler), **kwargs,
    )


async def test_custom_ca_bundle_takes_precedence_over_tls_flag(monkeypatch):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    real_client = httpx.AsyncClient

    def load_context(*, cadata):
        assert cadata == "pem from database"
        return context

    def make_client(**options):
        assert options["verify"] is context
        assert options["trust_env"] is False
        return real_client(**options)

    monkeypatch.setattr(ssl, "create_default_context", load_context)
    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    llm = make_llm(lambda request: completion("ok"), verify_tls=False, ca_bundle=" pem from database ")
    try:
        assert (await llm.chat([{"role": "user", "content": "Hi"}]))["content"] == "ok"
    finally:
        await llm.aclose()


async def test_invalid_ca_bundle_reports_configuration_error_without_sending(caplog):
    llm = make_llm(
        lambda request: pytest.fail("invalid CA configuration must not reach the transport"),
        verify_tls=False,
        ca_bundle="invalid PEM",
    )
    try:
        with pytest.raises(LLMNotConfiguredError, match="Некорректный PEM"):
            await llm.chat([{"role": "user", "content": "Hi"}])
    finally:
        await llm.aclose()
    assert "Не удалось загрузить PEM-сертификаты" in caplog.text


async def test_explicit_llm_tls_bypass_takes_precedence_over_saved_ca(monkeypatch):
    monkeypatch.setenv("GATEWAY_AGENT_LLM_VERIFY_TLS", "false")
    monkeypatch.setattr(agent_llm, "settings", Settings(_env_file=None))
    http_client = httpx.AsyncClient
    seen = {}

    def capture_client(**options):
        seen.update(options)
        return http_client(transport=httpx.MockTransport(lambda request: completion("ok")),
                           **{key: value for key, value in options.items() if key != "transport"})

    monkeypatch.setattr(httpx, "AsyncClient", capture_client)
    record = AgentLLM(connector="litellm_http", base_url="https://llm.test", model="test-model",
                      verify_tls=True, ca_bundle="unused when bypassing verification", timeout_seconds=10)
    llm = agents.make_llm(record)
    try:
        assert (await llm.chat([{"role": "user", "content": "Hi"}]))["content"] == "ok"
        assert seen["verify"] is False and seen["trust_env"] is False
    finally:
        await llm.aclose()


async def test_debug_llm_logs_exchange_metadata_without_secrets_or_dialog_content(caplog):
    payload = {"error": {"message": "wire response with sk-test-secret"}}
    llm = make_llm(lambda request: httpx.Response(429, json=payload, headers={"X-Request-ID": "upstream-429"}))
    caplog.set_level(logging.DEBUG, logger="gateway.backend.llm_client")
    try:
        with pytest.raises(LLMProviderError):
            await llm.structured([{"role": "user", "content": "Проверка лога"}], SCHEMA,
                                 log_context={"pass_id": 12, "attempt": 2})
    finally:
        await llm.aclose()
    request, response = [
        record for record in caplog.records
        if record.message.startswith(("LLM HTTP request exchange_id=", "LLM HTTP response exchange_id="))
    ]
    assert request.args[0] == response.args[0]
    assert "'pass_id': 12, 'attempt': 2" in request.message
    assert "bytes=" in request.message and "status=429" in response.message
    assert "sk-test-secret" not in caplog.text
    assert "Проверка лога" not in caplog.text
    assert "wire response" not in caplog.text


async def test_structured_call_sends_json_schema_and_parses_fenced_json():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return completion('```json\n{"message": "Привет", "task": null}\n```')

    llm = make_llm(handler)
    try:
        result = await llm.structured(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "{}"}], SCHEMA,
        )
    finally:
        await llm.aclose()
    assert result == {"message": "Привет", "task": None}
    assert len(requests) == 1
    body = requests[0]
    assert body["model"] == "test-model" and body["temperature"] == 0.2 and body["max_tokens"] == 2048
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["name"] == "response"
    # Grammar bounds that llama.cpp rejects are omitted; small bounds stay.
    projected = body["response_format"]["json_schema"]["schema"]
    assert "maxLength" not in projected["properties"]["message"]
    assert projected["properties"]["task"]["properties"]["text"]["maxLength"] == 100


async def test_structured_call_falls_back_to_json_object_when_schema_mode_is_rejected():
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if body["response_format"]["type"] == "json_schema":
            return httpx.Response(400, json={"error": {
                "message": "response_format of type json_schema is not supported by this model",
                "type": "invalid_request_error", "code": "invalid_request",
            }})
        return completion('Вот ответ: {"message": "ок"}')

    llm = make_llm(handler)
    try:
        result = await llm.structured([{"role": "user", "content": "x"}], SCHEMA)
    finally:
        await llm.aclose()
    assert result == {"message": "ок"}
    assert [body["response_format"] for body in requests] == [
        {"type": "json_schema", "json_schema": requests[0]["response_format"]["json_schema"]},
        {"type": "json_object"},
    ]


async def test_structured_call_reports_non_json_content():
    llm = make_llm(lambda request: completion("Извините, я не могу помочь."))
    try:
        with pytest.raises(LLMOutputError) as info:
            await llm.structured([{"role": "user", "content": "x"}], SCHEMA)
    finally:
        await llm.aclose()
    assert info.value.content == "Извините, я не могу помочь."


@pytest.mark.parametrize(
    ("response", "code", "retryable", "retry_after_ms"),
    [
        (httpx.Response(429, headers={"Retry-After": "2"}, json={"error": {"message": "slow down"}}),
         LLMErrorCode.RATE_LIMITED, True, 2000),
        (httpx.Response(429, json={"error": {"message": "Rate limit reached. Try again in 0.5s"}}),
         LLMErrorCode.RATE_LIMITED, True, 500),
        (httpx.Response(401, json={"error": {"message": "Incorrect API key provided: sk-test-secret"}}),
         LLMErrorCode.AUTHENTICATION, False, None),
        (httpx.Response(403, json={"error": {"message": "forbidden"}}), LLMErrorCode.AUTHORIZATION, False, None),
        (httpx.Response(404, json={"error": {"message": "model not found"}}), LLMErrorCode.MODEL_NOT_FOUND, False, None),
        (httpx.Response(503, text="upstream unavailable"), LLMErrorCode.UPSTREAM, True, None),
        (httpx.Response(413, json={"error": {"message": "too big"}}), LLMErrorCode.REQUEST_TOO_LARGE, False, None),
    ],
)
async def test_error_classification(response, code, retryable, retry_after_ms):
    llm = make_llm(lambda request: response)
    try:
        with pytest.raises(LLMProviderError) as info:
            await llm.chat([{"role": "user", "content": "PROMPT-MARKER-7f3a"}])
    finally:
        await llm.aclose()
    error = info.value
    assert error.code is code and error.retryable is retryable and error.retry_after_ms == retry_after_ms
    assert error.status_code == response.status_code
    assert "sk-test-secret" not in json.dumps(error.diagnostics(), ensure_ascii=False)
    if response.status_code == 401:
        assert error.provider_message == "Incorrect API key provided: ***"
    # Neither the prompt nor the key leaks into the safe message.
    assert "PROMPT-MARKER" not in error.safe_message and "sk-test-secret" not in error.safe_message


async def test_transport_failures_are_retryable():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    llm = make_llm(handler)
    try:
        with pytest.raises(LLMProviderError) as info:
            await llm.chat([{"role": "user", "content": "secret prompt"}])
    finally:
        await llm.aclose()
    assert info.value.code is LLMErrorCode.TIMEOUT and info.value.retryable

    def disconnect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    llm = make_llm(disconnect)
    try:
        with pytest.raises(LLMProviderError) as info:
            await llm.chat([{"role": "user", "content": "x"}])
    finally:
        await llm.aclose()
    assert info.value.code is LLMErrorCode.CONNECTION and info.value.retryable


def test_certificate_failure_is_diagnosed_when_transport_only_keeps_error_text():
    transport_error = httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate")
    error = OpenAICompatibleLLM.normalize_error(transport_error)
    assert error.code is LLMErrorCode.CONNECTION and error.status_code is None
    assert error.provider_code == "tls_certificate"
    assert error.provider_message == "Could not verify the LLM endpoint TLS certificate."


async def test_chat_returns_portal_response_shape_and_redacts_key():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer sk-test-secret"
        return httpx.Response(200, json={
            "model": "served", "choices": [{"message": {"role": "assistant", "content": "hi"},
                                            "finish_reason": "stop"}],
            "usage": {"total_tokens": 3},
        })

    llm = make_llm(handler)
    try:
        response = await llm.chat([{"role": "user", "content": "x"}], params={"max_tokens": 10})
    finally:
        await llm.aclose()
    assert response["content"] == "hi" and response["model"] == "served"
    assert response["finish_reason"] == "stop" and response["usage"] == {"total_tokens": 3}
    assert response["choices"][0]["message"]["content"] == "hi"


@pytest.mark.parametrize(("profile", "key"), [
    ({}, "sk-test-secret"),
    ({"auth_header_name": "X-Proxy-Key"}, "sk-test-secret"),
    ({"auth_scheme": "bearer"}, "sk-test-secret"),
    ({"auth_header_name": "Authorization", "auth_scheme": "bearer"}, "Bearer sk-test-secret"),
])
async def test_litellm_uses_portal_auth_profile_and_preserves_endpoint(profile, key):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.raw_path == b"/proxy%2Fteam/v1/chat/completions"
        assert request.headers["x-litellm-api-key"] == "sk-test-secret"
        assert "authorization" not in request.headers and "x-proxy-key" not in request.headers
        return completion("hi")

    llm = OpenAICompatibleLLM(
        base_url="https://llm.test/proxy%2Fteam/v1/chat/completions/?", api_key=key,
        model="test-model", connector="litellm_http", extra_config=profile,
        transport=httpx.MockTransport(handler),
    )
    try:
        assert (await llm.chat([{"role": "user", "content": "Hi"}]))["content"] == "hi"
    finally:
        await llm.aclose()


@pytest.mark.parametrize(("response", "stage", "code", "reason"), [
    (httpx.Response(307, headers={"Location": "https://other.test"}), "status",
     LLMErrorCode.INVALID_REQUEST, "redirected the request"),
    (httpx.Response(200, html="<h1>wrong route</h1>"), "decode",
     LLMErrorCode.UPSTREAM, "non-JSON response"),
    (httpx.Response(200, json={"choices": [{"message": None}]}), "decode",
     LLMErrorCode.UPSTREAM, "no valid completion choice"),
    (httpx.Response(200, json={"error": {"code": "proxy_error", "message": "PROMPT-MARKER sk-test-secret"}}),
     "decode", LLMErrorCode.UPSTREAM, "error in a successful HTTP response"),
])
async def test_llm_failure_logs_endpoint_status_and_reason(response, stage, code, reason, caplog):
    response.headers["x-request-id"] = "provider-id-123"
    llm = make_llm(lambda request: response, connector="litellm_http")
    try:
        with pytest.raises(LLMProviderError) as info:
            await llm.chat([{"role": "user", "content": "PROMPT-MARKER"}])
    finally:
        await llm.aclose()
    assert info.value.code is code and info.value.status_code == response.status_code
    assert "https://llm.test/v1/chat/completions" in caplog.text
    assert f"stage={stage} status={response.status_code}" in caplog.text
    assert reason in caplog.text and "provider-id-123" in caplog.text
    assert "sk-test-secret" not in caplog.text and "PROMPT-MARKER" not in caplog.text


async def test_request_build_error_is_diagnosed_before_transport(caplog):
    llm = make_llm(lambda request: pytest.fail("invalid body must not reach the transport"))
    try:
        with pytest.raises(LLMProviderError) as info:
            await llm.chat([{"role": "user", "content": "Hi"}], params={"temperature": float("nan")})
    finally:
        await llm.aclose()
    assert info.value.code is LLMErrorCode.INVALID_REQUEST and not info.value.retryable
    assert "stage=build" in caplog.text and "ValueError" in caplog.text


@pytest.mark.parametrize(("cause", "diagnostic"), [
    (socket.gaierror(socket.EAI_NONAME, "private hostname"), "dns_resolution"),
    (ssl.SSLCertVerificationError(1, "private hostname"), "tls_certificate"),
    (ssl.SSLError(1, "private hostname"), "tls_handshake"),
    (ConnectionRefusedError(errno.ECONNREFUSED, "private hostname"), "ECONNREFUSED"),
])
async def test_connection_failures_log_transport_text_and_cause_with_credentials_redacted(cause, diagnostic, caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "connect failed via http://proxy-user:proxy-password@proxy.test while using sk-test-secret",
            request=request,
        ) from cause

    llm = make_llm(handler, connector="litellm_http")
    try:
        with pytest.raises(LLMProviderError) as info:
            await llm.chat([{"role": "user", "content": "PROMPT-MARKER"}])
    finally:
        await llm.aclose()
    assert info.value.code is LLMErrorCode.CONNECTION and info.value.retryable
    assert info.value.status_code is None
    assert info.value.provider_code == diagnostic
    assert "stage=send status=None" in caplog.text and diagnostic in caplog.text
    assert "transport_error='ConnectError: connect failed via http://***@proxy.test" in caplog.text
    assert str(cause) in caplog.text
    for secret in ("sk-test-secret", "proxy-user", "proxy-password", "PROMPT-MARKER"):
        assert secret not in caplog.text


async def test_unconfigured_llm_fails_fast():
    llm = OpenAICompatibleLLM(base_url="", model="")
    try:
        assert not llm.configured
        with pytest.raises(LLMNotConfiguredError):
            await llm.chat([{"role": "user", "content": "x"}])
    finally:
        await llm.aclose()


def test_parse_json_object_tolerates_prose_and_rejects_non_objects():
    assert parse_json_object('{"a": 1}') == {"a": 1}
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('Ответ: {"a": 1} — готово.') == {"a": 1}
    with pytest.raises(ValueError):
        parse_json_object("no json here")
    with pytest.raises(TypeError):
        parse_json_object("[1, 2]")


def test_project_provider_schema_keeps_schemas_used_from_preserved_branches():
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string", "maxLength": 5000}},
        "oneOf": [{"$ref": "#/properties/a"}],
    }
    assert project_provider_schema(schema) is schema
    plain = {"type": "object", "properties": {"a": {"type": "string", "maxLength": 5000, "minLength": 1}}}
    assert project_provider_schema(plain) == {
        "type": "object", "properties": {"a": {"type": "string", "minLength": 1}},
    }
    assert project_provider_schema(True) is True


async def test_structured_fallback_cannot_extend_deadline():
    modes = []

    async def provider(request):
        mode = json.loads(request.content)["response_format"]["type"]
        modes.append(mode)
        if mode == "json_schema":
            return httpx.Response(400, json={"error": {"message": "response_format is not supported"}})
        await asyncio.Event().wait()

    llm = OpenAICompatibleLLM(
        base_url="https://model.test", api_key="test-key", model="m",
        timeout=0.05, transport=httpx.MockTransport(provider),
    )
    try:
        async with asyncio.timeout(3):
            with pytest.raises(LLMProviderError) as failure:
                await llm.structured([{"role": "user", "content": "request"}], SCHEMA)
        assert failure.value.code is LLMErrorCode.TIMEOUT
        assert modes == ["json_schema", "json_object"]
    finally:
        await llm.aclose()


async def test_connection_check_rejects_model_without_structured_mode(monkeypatch):
    requests = []

    def provider(request):
        body = json.loads(request.content)
        requests.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": {"message": "response_format is not supported"}})
        return completion("plain chat works")

    llm = make_llm(provider)
    monkeypatch.setattr(agent_llm, "make_llm", lambda record: llm)
    result = await agent_llm.check_llm(AgentLLM(id=1))
    assert result["status"] == "unavailable"
    assert [body["response_format"]["type"] for body in requests] == ["json_schema", "json_object"]
