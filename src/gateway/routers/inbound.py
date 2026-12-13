"""Callbacks from external systems: assignment events and legacy A2A results."""
import asyncio
import logging

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pybotx.bot.api.responses.bot_disabled import build_bot_disabled_response
from pybotx.bot.api.responses.command_accepted import build_command_accepted_response
from pybotx.bot.api.responses.unverified_request import build_unverified_request_response
from pybotx.bot.exceptions import UnknownBotAccountError, UnverifiedRequestError

from .. import db
from ..backend import agents, assignments
from ..backend.bot import bot
from ..backend.models import NotificationIntegration
from ..security import integration_token

router = APIRouter()
logger = logging.getLogger("gateway")


@router.post("/command", status_code=202)
async def botx_command(request: Request):
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise TypeError("BotX command must be an object")
        completion = bot.async_execute_raw_bot_command(
            payload, verify_request=True, request_headers=request.headers,
        )
    except UnverifiedRequestError as exc:
        return JSONResponse(build_unverified_request_response(status_message=str(exc)), status_code=401)
    except (TypeError, ValueError, UnknownBotAccountError):
        # Verification runs before the collector task starts, so an unknown or
        # mismatched bot account is reported here. Handler failures arrive
        # through the awaited task below.
        return JSONResponse(build_bot_disabled_response("Invalid BotX command or unknown bot"), status_code=503)

    try:
        # The collector owns the handler even if CTS closes its HTTP connection.
        await asyncio.shield(completion)
    except Exception:
        logger.exception("BotX command did not complete")
        return JSONResponse(build_bot_disabled_response("Could not process BotX command"), status_code=503)
    return build_command_accepted_response()


@router.post("/api/v1/integrations/assignments/events", status_code=202)
async def assignment_event(
    event: assignments.AssignmentCallback,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None, include_in_schema=False),
    x_assignment_connector: str | None = Header(default=None),
):
    if x_api_key is None:
        scheme, _, secret = (authorization or "").partition(" ")
        if scheme.casefold() == "bearer":
            x_api_key = secret
    if not x_api_key or not x_api_key.startswith("ntf_") or not x_assignment_connector:
        raise HTTPException(401, "Invalid assignment event credentials")
    async with db.Session.begin() as session:
        token = await integration_token(session, x_api_key, "assignment_events")
        system = (
            await session.get(NotificationIntegration, token.integration_id)
            if token is not None
            else None
        )
        if system is None or system.a2a_source != x_assignment_connector:
            raise HTTPException(401, "Invalid assignment event credentials")
        await assignments.enqueue_assignment_event(session, system.id, event, bot_scope=token.bot_id)
    return {"status": "accepted"}


@router.post(
    "/api/v1/a2a/results",
    status_code=204,
    deprecated=True,
    summary="Receive a legacy A2A callback",
)
async def a2a_result(
    body: agents.A2AResult,
    response: Response,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None),
    x_assignment_connector: str | None = Header(default=None),
):
    """Pochemuchka → Clouds (CONTRACT.md): 204 once stored or for an exact repeat, 404 unknown task, 409 conflict."""
    secret = x_api_key
    if secret is None:
        scheme, _, bearer = (authorization or "").partition(" ")
        secret = bearer if scheme.casefold() == "bearer" else None
    if not secret or not secret.startswith("ntf_"):
        raise HTTPException(401, "Invalid A2A result credentials")
    async with db.Session.begin() as session:
        token = await integration_token(session, secret, "a2a_results")
        system = (
            await session.get(NotificationIntegration, token.integration_id)
            if token is not None
            else None
        )
        if system is None or (
            system.a2a_source
            and x_assignment_connector is not None
            and x_assignment_connector != system.a2a_source
        ):
            raise HTTPException(401, "Invalid A2A result credentials")
        await agents.accept_result(session, system.id, body, bot_scope=token.bot_id)
    response.headers["Cache-Control"] = "no-store"
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
