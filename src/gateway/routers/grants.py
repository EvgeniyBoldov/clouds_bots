"""Admin API for user grants and per-chat settings."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select

from .. import db
from ..backend import botx_client
from ..backend.identity import display_name
from ..backend.models import Bot, Chat, InternalBot, UserGrant
from ..schemas import ChatSettings, GrantRequest
from ..security import authorized
from ..services.identity import (
    botx_user_huid,
    grant_response,
    resolve_botx_user_by_ad,
    resolve_botx_user_by_email,
    resolve_botx_user_by_huid,
)

router = APIRouter()


async def resolve_grant_identity(session, req: GrantRequest):
    if req.internal_bot_id:
        internal_bot = await session.get(InternalBot, req.internal_bot_id)
    elif req.bot_id:
        internal_bot = await session.scalar(
            select(InternalBot).where(InternalBot.botx_id == req.bot_id)
        )
    else:
        raise HTTPException(422, "Internal bot is required")
    if not internal_bot:
        raise HTTPException(404, "Internal bot not found")

    identity = req.identity.strip()
    if not identity:
        raise HTTPException(422, "Identity is required")
    if req.identity_type == "ad" and not req.ad_domain:
        raise HTTPException(422, "AD domain is required for an AD account")
    if req.identity_type != "ad" and req.ad_domain:
        raise HTTPException(422, "AD domain is only valid for an AD account")

    resolved_user = None
    if req.identity_type == "huid":
        try:
            resolved_huid = str(uuid.UUID(identity))
        except ValueError as exc:
            raise HTTPException(422, "HUID must be a UUID") from exc
        identity_value = resolved_huid
    else:
        bot_record = (
            await session.get(Bot, internal_bot.botx_id) if internal_bot.botx_id else None
        )
        if (
            not bot_record
            or not bot_record.enabled
            or not bot_record.cts_url
            or not bot_record.secret_key
        ):
            raise HTTPException(
                422, "Link a connected BotX to resolve users by email or AD"
            )
        try:
            if req.identity_type == "email":
                if "@" not in identity or any(char.isspace() for char in identity):
                    raise HTTPException(422, "Email address is invalid")
                resolved_user = await resolve_botx_user_by_email(bot_record, identity)
            else:
                resolved_user = await resolve_botx_user_by_ad(
                    bot_record, identity, req.ad_domain.strip()
                )
        except HTTPException:
            raise
        except (botx_client.BotXClientError, TimeoutError) as exc:
            raise HTTPException(502, "Could not resolve user through BotX") from exc
        if resolved_user is None:
            raise HTTPException(404, "User not found on this eXpress server")
        resolved_huid = str(botx_user_huid(resolved_user))
        identity_value = identity

    return internal_bot, resolved_huid, identity_value, resolved_user


def profile_name(profile: dict | None) -> str | None:
    if profile:
        return display_name(profile.get("full_name") or profile.get("name") or profile.get("public_name"))
    return None


@router.post("/api/v1/admin/grants/resolve", dependencies=[Depends(authorized)])
async def preview_grant(req: GrantRequest):
    async with db.Session() as session:
        _, huid, _, profile = await resolve_grant_identity(session, req)
    return {"user_huid": huid, "display_name": profile_name(profile)}


@router.post("/api/v1/admin/grants", dependencies=[Depends(authorized)])
async def create_grant(req: GrantRequest):
    async with db.Session() as session:
        internal_bot, resolved_huid, identity_value, profile = await resolve_grant_identity(session, req)
        if req.resolved_huid is not None and str(req.resolved_huid) != resolved_huid:
            raise HTTPException(409, "Пользователь изменился. Повторите поиск перед выдачей доступа.")
        existing = await session.scalar(select(UserGrant).where(
            UserGrant.internal_bot_id == internal_bot.id,
            UserGrant.user_id == resolved_huid,
            UserGrant.permission == req.permission,
        ))
        if profile is None and internal_bot.botx_id and not (existing and existing.display_name):
            bot = await session.get(Bot, internal_bot.botx_id)
            profile = await resolve_botx_user_by_huid(bot, uuid.UUID(resolved_huid))
        name = profile_name(profile)
        email = (profile or {}).get("email")
        email = email.strip() if isinstance(email, str) and 0 < len(email.strip()) <= 320 else None
        grant = existing or UserGrant(
            internal_bot_id=internal_bot.id,
            user_id=resolved_huid,
            identity_type=req.identity_type,
            identity_value=identity_value,
            ad_domain=req.ad_domain.strip() if req.ad_domain else None,
            permission=req.permission,
        )
        if name:
            grant.display_name = name
        if email:
            grant.email = email
        session.add(grant)
        await session.commit()
        await session.refresh(grant)
        return {"status": "granted", "grant": grant_response(grant)}


@router.get("/api/v1/admin/grants", dependencies=[Depends(authorized)])
async def list_grants():
    async with db.Session() as session:
        return [
            grant_response(grant)
            for grant in (await session.scalars(select(UserGrant))).all()
        ]


@router.delete("/api/v1/admin/grants/{grant_id}", dependencies=[Depends(authorized)])
async def delete_grant(grant_id: int):
    async with db.Session() as session:
        grant = await session.get(UserGrant, grant_id)
        if grant is None:
            raise HTTPException(404, "Grant not found")
        await session.delete(grant)
        await session.commit()
    return Response(status_code=204)


@router.put("/api/v1/admin/chats", dependencies=[Depends(authorized)])
async def update_chat(req: ChatSettings):
    async with db.Session() as session:
        if not await session.get(Bot, req.bot_id):
            raise HTTPException(404, "Bot not found")
        row = await session.scalar(
            select(Chat).where(Chat.bot_id == req.bot_id, Chat.chat_id == req.chat_id)
        )
        if row is None:
            row = Chat(bot_id=req.bot_id, chat_id=req.chat_id, chat_type="group")
        row.history_enabled, row.handler_name = req.history_enabled, req.handler_name
        session.add(row)
        await session.commit()
    return {"status": "updated"}
