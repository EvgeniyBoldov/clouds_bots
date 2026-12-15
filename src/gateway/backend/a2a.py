"""A2A contract schemas and the client for external task submission."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

from . import credential_trace, http_clients
from .agent_common import logger
from .config import settings
from .http_activity import observe_http
from .integrations import ExternalSystem
from .models import AgentTask

A2A_TASKS_PATH = "/api/v1/a2a/tasks"
A2A_CONFIRM_COMMAND = "/a2a-confirm"
A2A_INPUT_MAX_CHARS = 4000
PORTAL_A2A_PATH_ALIASES = (
    "/api/v1/integrations/assignments",
    "/api/v1/integrations/durable-runs",
    "/api/v1/a2a",
    "/api/v1",
)
TASK_ID_PREFIX = "task-"
A2A_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "interaction_required"})


class AcceptedTask(BaseModel):
    task_id: str = Field(min_length=1)


class A2APendingTask(BaseModel):
    task_id: str
    conversation_id: str
    status: Literal["queued", "running", "waiting_timer", "waiting_input"]


class A2APause(BaseModel):
    pause_id: UUID
    question: str = Field(min_length=1)
    expires_at: AwareDatetime


class A2AWaitingConfirmation(BaseModel):
    task_id: str
    conversation_id: str
    status: Literal["waiting_confirmation"]
    confirmation: A2APause


class A2AWaitingInput(BaseModel):
    task_id: str
    conversation_id: str
    status: Literal["waiting_input"]
    input: A2APause


class A2ATaskOutcome(BaseModel):
    """Terminal task state returned by polling."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    event_id: str = Field(min_length=1, max_length=255)
    task_id: str = Field(min_length=1, max_length=255)
    conversation_id: str = Field(min_length=1, max_length=255)
    status: str = Field(min_length=1, max_length=32)
    result: JsonValue = None
    error: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> A2ATaskOutcome:
        error = self.error or {}
        if self.status == "succeeded" and "result" not in self.model_fields_set:
            raise ValueError("A succeeded task requires result")
        if self.status in {"failed", "cancelled"} and not (
            isinstance(error.get("code"), str) and error["code"].strip()
            and isinstance(error.get("message"), str) and error["message"].strip()
        ):
            raise ValueError("A failed task requires error.code and error.message")
        if self.status == "interaction_required" and not self.result and not self.error:
            raise ValueError("interaction_required requires result or error")
        return self

    def outcome(self) -> dict[str, Any]:
        if self.error is not None:
            return {"error": self.error, **({"result": self.result} if self.result else {})}
        return {"result": self.result}


class A2AResult(A2ATaskOutcome):
    """Callback payload for integrations using the text result contract."""

    result: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_result_text(self) -> A2AResult:
        if self.status not in A2A_TERMINAL_STATUSES:
            raise ValueError("A2A callbacks require a terminal status")
        text = (self.result or {}).get("text")
        if self.status == "succeeded" and not (isinstance(text, str) and text.strip()):
            raise ValueError("A succeeded task requires result.text")
        return self


class TaskSubmissionRejected(Exception):
    """The portal definitively refused the task; retrying with the same key cannot help."""

    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def a2a_tasks_url(url: str, *, allow_custom_path: bool = False) -> str:
    """Resolve known portal route aliases and preserve explicit custom A2A routes."""
    try:
        base = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise ValueError("Некорректный адрес приёма поручений A2A.") from exc
    if not base.host or base.scheme not in {"http", "https"}:
        raise ValueError("Укажите полный адрес приёма поручений A2A с http:// или https://.")
    if base != base.copy_with(query=None, fragment=None) or base.userinfo:
        raise ValueError("Укажите адрес A2A без параметров и учётных данных.")
    path = base.raw_path.decode("ascii").rstrip("/")
    if path.endswith(A2A_TASKS_PATH):
        return str(base.copy_with(raw_path=path.encode("ascii")))
    for alias in PORTAL_A2A_PATH_ALIASES:
        if path.endswith(alias):
            return str(base.copy_with(raw_path=(path.removesuffix(alias) + A2A_TASKS_PATH).encode("ascii")))
    if path and allow_custom_path:
        return str(base)
    marker = path.find("/api/v1/")
    prefix = path[:marker] if marker >= 0 else path
    return str(base.copy_with(raw_path=(prefix + A2A_TASKS_PATH).encode("ascii")))


class A2AClient:
    def __init__(self, system: ExternalSystem, *, allow_custom_path: bool = False) -> None:
        self.system = system
        self.url = a2a_tasks_url(system.url, allow_custom_path=allow_custom_path)
        self.headers = system.auth_headers()
        self.source = None
        if system.source is not None:
            self.source = system.assignment_source()
            self.headers["X-Assignment-Connector"] = system.source

    async def _request(
        self, method: str, url: str, task_id: str, *, payload: dict | None = None,
    ) -> httpx.Response:
        exchange_id = uuid4().hex if logger.isEnabledFor(logging.DEBUG) else None
        headers = self.headers | {"Cache-Control": "no-cache"} if method == "GET" else self.headers
        started = time.monotonic()
        stage = "build"
        verify_tls = self.system.effective_verify_tls
        try:
            client = http_clients.get_client(verify=verify_tls, trust_env=False)
            request = client.build_request(method, url, json=payload, headers=headers, timeout=15)
            if exchange_id is not None:
                logger.debug(
                    "A2A HTTP request exchange_id=%s task_id=%r integration_id=%s system=%r "
                    "method=%s url=%r auth_type=%r timeout=%r verify_tls=%r saved_verify_tls=%r "
                    "trust_env=False bytes=%d",
                    exchange_id, task_id, self.system.id, self.system.name, request.method, str(request.url),
                    self.system.auth_type, request.extensions.get("timeout"), verify_tls, self.system.verify_tls,
                    len(request.content),
                )
            stage = "send"
            logger.info("A2A request %s %s task_id=%r", method, url, task_id)
            route = "/api/v1/a2a/tasks" if method == "POST" else "/api/v1/a2a/tasks/{task_id}"
            if request.url.path.endswith("/responses"):
                route = "/api/v1/a2a/tasks/{task_id}/responses"
            if A2A_TASKS_PATH not in request.url.path:
                route = "Настроенный маршрут A2A"
            response = await observe_http(
                "a2a", method, route, client.send(request),
                integration_id=self.system.id, task_id=task_id,
            )
        except (httpx.RequestError, httpx.InvalidURL, ValueError, asyncio.CancelledError) as exc:
            logger.warning("A2A request failed %s %s task_id=%r stage=%s error=%s elapsed=%.3fs",
                           method, url, task_id, stage, type(exc).__name__, time.monotonic() - started)
            logger.debug("A2A HTTP exchange failed exchange_id=%s task_id=%r stage=%s error=%r",
                         exchange_id, task_id, stage, exc, exc_info=True)
            raise
        logger.info("A2A response %s %s task_id=%r status=%d content_type=%r bytes=%d elapsed=%.3fs",
                    method, url, task_id, response.status_code, response.headers.get("Content-Type"),
                    len(response.content), time.monotonic() - started)
        if exchange_id is not None:
            logger.debug(
                "A2A HTTP response exchange_id=%s task_id=%r status=%d reason=%r http_version=%r "
                "elapsed=%.3fs bytes=%d",
                exchange_id, task_id, response.status_code, response.reason_phrase, response.http_version,
                time.monotonic() - started, len(response.content),
            )
        return response

    async def submit(self, payload: dict) -> str:
        """POST the task; returns the accepted task_id. Transport errors propagate for retries."""
        if credential_trace.enabled():
            credential_trace.trace(
                "gateway_a2a_post", task_id=payload["task_id"], conversation_id=payload.get("conversation_id"),
                integration_id=self.system.id, connector=self.system.source,
                a2a_bearer_fp=credential_trace.fingerprint(self.system.token) if self.system.auth_type == "bearer" else None,
                agent=payload.get("agent"), body_fields=sorted(payload),
                data_fields=sorted(payload.get("data") or {}),
                credentials=[{
                    "source_slug": item["source_slug"], "auth_type": item["auth_type"],
                    "blob_fp": credential_trace.fingerprint(item["token"]),
                } for item in (payload.get("credentials") or [])],
            )
        response = await self._request("POST", self.url, payload["task_id"], payload=payload)
        if credential_trace.enabled():
            credential_trace.trace(
                "gateway_a2a_post_response", task_id=payload["task_id"], http_status=response.status_code,
                response_bytes=len(response.content),
            )
        if response.status_code == 202:
            try:
                accepted = AcceptedTask.model_validate(response.json())
            except ValueError as exc:
                raise RuntimeError("Исполнитель A2A вернул некорректное подтверждение поручения.") from exc
            if accepted.task_id != payload["task_id"]:
                raise RuntimeError("Исполнитель A2A подтвердил другой task_id.")
            return accepted.task_id
        if response.is_success:
            raise TaskSubmissionRejected(
                "a2a_unexpected_submit_status",
                f"Исполнитель A2A вернул HTTP {response.status_code} при отправке поручения. "
                "Ожидается HTTP 202 с task_id. Проверьте адрес приёма поручений.",
                response.status_code,
            )
        code = _error_code(response)
        permanent = response.status_code in {401, 403, 404, 409, 422} or (
            response.status_code == 503 and code == "a2a_result_route_unavailable"
        )
        if permanent:
            detail = (
                f"Исполнитель A2A отклонил поручение (HTTP {response.status_code})."
                if "credentials" in payload else _safe_detail(response)
            )
            raise TaskSubmissionRejected(code or "rejected", detail, response.status_code)
        response.raise_for_status()

    def _task_url(self, task_id: str) -> str:
        return f"{self.url.rstrip('/')}/{quote(task_id, safe='')}"

    async def respond(self, task_id: str, payload: dict) -> None:
        response = await self._request("POST", f"{self._task_url(task_id)}/responses", task_id, payload=payload)
        if response.status_code == 202:
            if AcceptedTask.model_validate(response.json()).task_id != task_id:
                raise ValueError("Исполнитель A2A подтвердил другое поручение.")
            return
        if 400 <= response.status_code < 500 and response.status_code != 429:
            raise TaskSubmissionRejected(_error_code(response) or "a2a_response_rejected",
                                         _safe_detail(response), response.status_code)
        response.raise_for_status()
        raise ValueError(f"Ожидается HTTP 202 при доставке подтверждения, получен HTTP {response.status_code}.")

    async def poll(
        self, task_id: str, conversation_id: str,
    ) -> A2ATaskOutcome | A2AWaitingConfirmation | A2AWaitingInput | None:
        url = self._task_url(task_id)
        response = await self._request("GET", url, task_id)
        if response.status_code in {401, 403, 404, 405, 410, 422}:
            raise TaskSubmissionRejected(_error_code(response) or "a2a_poll_rejected",
                                         _safe_detail(response), response.status_code)
        response.raise_for_status()
        data = response.json()
        status = data.get("status") if isinstance(data, dict) else None
        if status == "waiting_confirmation":
            outcome = A2AWaitingConfirmation.model_validate(data)
        elif status == "waiting_input" and data.get("input") is not None:
            outcome = A2AWaitingInput.model_validate(data)
        elif isinstance(status, str) and status in A2A_TERMINAL_STATUSES:
            outcome = A2ATaskOutcome.model_validate(data)
        else:
            outcome = A2APendingTask.model_validate(data)
        if outcome.task_id != task_id or outcome.conversation_id != conversation_id:
            raise TaskSubmissionRejected("a2a_poll_mismatch", "Исполнитель A2A вернул данные другого поручения.", 200)
        return None if isinstance(outcome, A2APendingTask) else outcome


def _error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
        code = body.get("code")
        if isinstance(code, str):
            return code
        detail = body.get("detail")
    except (ValueError, AttributeError):
        return None
    return detail.get("code") if isinstance(detail, dict) else None


def _safe_detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if isinstance(detail, str) and detail.strip():
        return detail.strip()[:500]
    return f"HTTP {response.status_code}"


def task_payload(
    task: AgentTask, source: dict[str, str] | None, *, credentials: list[dict[str, str]] | None = None,
) -> dict:
    """Build the CONTRACT.md task body from the stored delegation."""
    user: dict[str, Any] = {"clouds": task.initiator_huid}
    # Everything the gateway knows about the initiator travels with the task.
    if task.initiator_name:
        user["name"] = task.initiator_name
    if task.initiator_mail:
        user["mail"] = task.initiator_mail
    identity = task.initiator_identity or {}
    if identity.get("ad_login") and identity.get("ad_domain"):
        user["ad_login"] = identity["ad_login"]
        user["ad_domain"] = identity["ad_domain"]
    if task.initiator_timezone:
        # The initiator's device zone; data.timezone stays the gateway's own.
        user["timezone"] = task.initiator_timezone
    data: dict[str, Any] = {"text": task.text, "timezone": settings.kopatych_timezone}
    if task.referenced_context:
        data["referenced_context"] = task.referenced_context
    body = {
        "task_id": task.task_id,
        "conversation_id": task.conversation_id,
        "user": user,
        "data": data,
    }
    if source is not None:
        body["source"] = source
    if task.allow_confirmation:
        body["allow_confirmation"] = True
    if task.allow_input:
        body["allow_input"] = True
    agent_slug = (task.a2a_target or {}).get("slug")
    if agent_slug:
        # Identifies the selected agent inside the external system.
        body["agent"] = agent_slug
    if credentials:
        # CONTRACT.md run-scoped credentials: ciphertext blobs bound to this
        # task, decryptable at the portal admission boundary only.
        body["credentials"] = credentials
    return body
