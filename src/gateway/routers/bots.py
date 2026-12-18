"""Admin API for BotX connections, bot templates and delivery logs."""
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select

from .. import db
from ..backend.models import Bot, InternalBot, Job
from ..bots.base import get_template, template_catalog
from ..schemas import (
    BotCreateRequest,
    BotTemplateUpdate,
    BotXBindingRequest,
    BotXCreateRequest,
    BotXSecretKeyRequest,
    BotXUpdateRequest,
    JournalQuery,
)
from ..security import authorized
from ..services.bots import (
    bot_record_response,
    check_botx_connection,
    publish_botx_credentials,
    register_botx,
    set_bot_slug,
    set_botx_handler,
    validate_botx_secret_key,
)
from ..services.integrations import delivery_logs

router = APIRouter()


@router.get("/api/v1/admin/bot-templates", dependencies=[Depends(authorized)])
async def list_bot_templates():
    return template_catalog()


@router.get("/api/v1/admin/bots", dependencies=[Depends(authorized)])
async def list_bots():
    async with db.Session() as session:
        rows = (await session.scalars(select(Bot))).all()
        return [bot_record_response(record) for record in rows]


@router.get("/api/v1/admin/botx", dependencies=[Depends(authorized)])
async def list_botx():
    async with db.Session() as session:
        rows = await session.execute(
            select(Bot, InternalBot).outerjoin(InternalBot, InternalBot.botx_id == Bot.id)
            .order_by(Bot.name, Bot.id)
        )
        return [{
            **bot_record_response(record),
            "internal_bot_id": linked.id if linked else None,
            "internal_bot_name": linked.name if linked else None,
        } for record, linked in rows]


@router.post("/api/v1/admin/botx/{bot_id}/check", dependencies=[Depends(authorized)])
async def check_botx(bot_id: uuid.UUID):
    async with db.Session() as session:
        record = await session.get(Bot, bot_id)
        if record is None:
            raise HTTPException(404, "Подключение BotX не найдено.")
        chat_count = await check_botx_connection(record)
    return {"status": "ok", "chat_count": chat_count}


@router.post("/api/v1/admin/bots", dependencies=[Depends(authorized)], status_code=201)
async def create_bot(req: BotCreateRequest):
    return await register_botx(req, req.template_id)


@router.post("/api/v1/admin/botx", dependencies=[Depends(authorized)], status_code=201)
async def create_botx(req: BotXCreateRequest):
    return await register_botx(req, None)


@router.patch("/api/v1/admin/bots/{bot_id}", dependencies=[Depends(authorized)])
async def update_bot_template(bot_id: uuid.UUID, req: BotTemplateUpdate):
    if get_template(req.template_id) is None:
        raise HTTPException(422, "Unknown bot template")
    async with db.Session() as session:
        record = await session.get(Bot, bot_id)
        if record is None:
            raise HTTPException(404, "Bot not found")
        record.template_id = req.template_id
        linked = await session.scalar(
            select(InternalBot).where(InternalBot.botx_id == bot_id)
        )
        if linked:
            linked.template_id = req.template_id
        await session.commit()
        await session.refresh(record)
        return bot_record_response(record)


@router.patch(
    "/api/v1/admin/botx/{botx_id}/secret-key",
    dependencies=[Depends(authorized)],
    status_code=204,
)
async def set_botx_secret_key(botx_id: uuid.UUID, req: BotXSecretKeyRequest):
    validate_botx_secret_key(req.secret_key)
    async with db.Session.begin() as session:
        connection = await session.get(Bot, botx_id, with_for_update=True)
        if connection is None:
            raise HTTPException(404, "BotX connection not found")
        if connection.secret_key == req.secret_key:
            return
        connection.secret_key = req.secret_key
        connection.credential_revision += 1

    if connection.enabled and connection.cts_url:
        publish_botx_credentials(connection)


@router.delete("/api/v1/admin/botx/{botx_id}", dependencies=[Depends(authorized)], status_code=204)
async def delete_botx(botx_id: uuid.UUID):
    async with db.Session.begin() as session:
        connection = await session.get(Bot, botx_id, with_for_update=True)
        if connection is None:
            raise HTTPException(404, "BotX connection not found")
        await session.delete(connection)
    return Response(status_code=204)


@router.put("/api/v1/admin/botx/{botx_id}", dependencies=[Depends(authorized)])
async def update_botx(botx_id: uuid.UUID, req: BotXUpdateRequest):
    name = req.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(422, "BotX name is invalid")
    if req.secret_key is not None:
        validate_botx_secret_key(req.secret_key)

    async with db.Session.begin() as session:
        connection = await session.get(Bot, botx_id, with_for_update=True)
        if not connection:
            raise HTTPException(404, "BotX connection not found")
        if "internal_bot_id" in req.model_fields_set:
            await set_botx_handler(session, botx_id, req.internal_bot_id)
        await set_bot_slug(session, connection, req.slug)
        connection.name = name
        cts_url = str(req.cts_url) if req.cts_url else connection.cts_url
        secret = req.secret_key if req.secret_key is not None else connection.secret_key
        changed = (cts_url, secret) != (connection.cts_url, connection.secret_key)
        if changed:
            connection.cts_url, connection.secret_key = cts_url, secret
            connection.credential_revision += 1

    if changed and connection.enabled and connection.cts_url and connection.secret_key:
        publish_botx_credentials(connection)
    return bot_record_response(connection)


@router.put("/api/v1/admin/botx/{botx_id}/handler", dependencies=[Depends(authorized)])
async def bind_botx_handler(botx_id: uuid.UUID, req: BotXBindingRequest):
    async with db.Session.begin() as session:
        connection = await session.get(Bot, botx_id, with_for_update=True)
        if not connection:
            raise HTTPException(404, "BotX connection not found")
        await set_botx_handler(session, botx_id, req.internal_bot_id)
    return {"internal_bot_id": req.internal_bot_id}


@router.get("/api/v1/admin/botx/{bot_id}/logs", dependencies=[Depends(authorized)])
async def botx_delivery_logs(
    bot_id: uuid.UUID,
    filters: Annotated[JournalQuery, Query()],
):
    async with db.Session() as session:
        if not await session.get(Bot, bot_id):
            raise HTTPException(404, "BotX connection not found")
        return await delivery_logs(session, filters, Job.bot_id == bot_id)
