"""Incoming commands from BotX."""
import asyncio
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pybotx.bot.api.responses.bot_disabled import build_bot_disabled_response
from pybotx.bot.api.responses.command_accepted import build_command_accepted_response
from pybotx.bot.api.responses.unverified_request import build_unverified_request_response
from pybotx.bot.exceptions import UnknownBotAccountError, UnverifiedRequestError

from ..backend.bot import bot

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
