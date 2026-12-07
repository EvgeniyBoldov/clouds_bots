"""ML Portal (Почемучка) wire models and the REST client for assignments."""
from __future__ import annotations

import logging
from dataclasses import replace
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, model_validator

from gateway.backend.connectors import RestConnector
from gateway.backend.integrations import ExternalSystem
from gateway.backend.models import KopatychRun

logger = logging.getLogger(__name__)

TERMINAL = frozenset({"completed", "failed", "cancelled"})
QUESTIONS = frozenset({"waiting_input", "waiting_confirmation"})
PORTAL_PATH = "/api/v1/integrations/assignments"
LEGACY_PATH = "/api/v1/integrations/durable-runs"


class PortalRun(BaseModel):
    run_id: UUID
    status: str = Field(default="queued", min_length=1, max_length=32)


class PortalEvent(BaseModel):
    event_id: UUID
    sequence: int
    kind: str
    payload: dict


class PortalEvents(BaseModel):
    items: list[PortalEvent]


class AssignmentCallback(BaseModel):
    run_id: UUID
    event_id: UUID
    sequence: int = Field(gt=0, le=2_147_483_647)
    kind: str
    status: str
    result: dict

    @model_validator(mode="after")
    def validate_event(self):
        allowed = {
            "progress": {"running", "waiting_timer"},
            "question": QUESTIONS,
            "final": TERMINAL,
        }
        if self.status not in allowed.get(self.kind, ()):
            raise ValueError("Invalid assignment event kind or status")
        body = self.result.get("text")
        if body is None:
            if self.status not in {"failed", "cancelled"}:
                raise ValueError("Assignment event requires text")
        elif not isinstance(body, str) or not body.strip() or "\x00" in body:
            raise ValueError("Assignment event text must be non-blank and contain no null characters")
        if self.kind == "question":
            schema = self.result.get("response_schema")
            if (_uuid(self.result.get("pause_id")) is None or not isinstance(schema, dict)
                    or schema.get("type") not in ("string", "boolean")):
                raise ValueError("Question requires a pause ID and a string or boolean response schema")
        return self


class PortalClient(RestConnector):
    def __init__(self, system: ExternalSystem, *, legacy: bool = False) -> None:
        self.legacy = legacy
        if legacy:
            logger.warning(
                "Legacy ML Portal durable-runs transport is deprecated; "
                "point the integration at %s",
                PORTAL_PATH,
            )
        if not legacy:
            system.assignment_source()
        self.base_url = httpx.URL(system.url)
        path = self.base_url.path.rstrip("/")
        if not legacy and not path:
            path = PORTAL_PATH
        elif not legacy and path.endswith(LEGACY_PATH):
            path = path.removesuffix(LEGACY_PATH) + PORTAL_PATH
        if (not path.endswith(LEGACY_PATH if legacy else PORTAL_PATH)
                or self.base_url.query or self.base_url.fragment or self.base_url.userinfo):
            raise ValueError("Configure the ML Portal assignments collection URL")
        self.base_url = self.base_url.copy_with(path=path)
        super().__init__(replace(system, url=str(self.base_url)))

    async def request(self, method, *, route="", params=None, payload=None):
        headers = None if self.legacy else {
            "X-Assignment-Connector": self.system.source,
        }
        return await super().request(
            method, route, params=params, json=payload, extra_headers=headers,
        )

    async def admit(self, payload: dict) -> PortalRun:
        response = await self.request("POST", payload=payload)
        return PortalRun.model_validate(response.json())

    async def reply(self, run_id: UUID, pause_id: UUID, event_id: str, value: str | bool, sender: str) -> None:
        payload = {"event_id": event_id, "pause_id": str(pause_id), "value": value}
        if not self.legacy:
            payload["user"] = {"clouds": sender}
        await self.request("POST", route=f"{run_id}/responses", payload=payload)

    async def cancel(self, run_id: UUID, event_id: str, sender: str) -> None:
        payload = {"event_id": event_id}
        if not self.legacy:
            payload["user"] = {"clouds": sender}
        await self.request("POST", route=f"{run_id}/cancel", payload=payload)

    async def events(self, run: KopatychRun) -> list[PortalEvent]:
        response = await self.request("GET", route=f"{run.run_id}/events", params={
            "after_sequence": run.cursor, "limit": 10,
        })
        payload = response.json()
        if not self.legacy and (
            payload.get("run_id") != str(run.run_id)
            or payload.get("user") != {"clouds": run.sender_id}
            or payload.get("reply_to") != _destination(
                self.system.assignment_source(), run.transport_bot_id, run.chat_id, run.source_message_id,
            )
        ):
            raise ValueError("Portal delivery does not match the stored BotX binding")
        return PortalEvents.model_validate(payload).items

    async def ack(self, run_id: UUID, event_id: UUID, message_id: UUID) -> None:
        await self.request("POST", route=f"{run_id}/events/{event_id}/ack", payload={
            "external_message_id": str(message_id),
        })


def _portal(system: ExternalSystem, *, stored_url: str | None = None) -> PortalClient | None:
    if system.protocol == "a2a" or system.auth_type != "bearer" or not system.token:
        return None
    if stored_url is not None and httpx.URL(stored_url).path.rstrip("/").endswith(LEGACY_PATH):
        if system.url.rstrip("/") != stored_url.rstrip("/"):
            return None
        return PortalClient(system, legacy=True)
    if not system.source:
        return None
    client = PortalClient(system)
    return client if stored_url is None or stored_url == str(client.base_url) else None


def _destination(source: dict[str, str], bot_id: UUID, chat_id: UUID, source_id: UUID) -> dict:
    return {**source, "data": {"bot_id": str(bot_id), "chat_id": str(chat_id), "message_id": str(source_id)}}


def _uuid(value: object) -> UUID | None:
    try:
        return UUID(str(value))
    except ValueError:
        return None
