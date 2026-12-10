"""Admin API for external systems, A2A agents and notification tokens."""
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from sqlalchemy import or_, select

from .. import db
from ..backend.models import (
    Bot,
    ExternalA2AAgent,
    Job,
    NotificationIntegration,
    NotificationRoute,
    NotificationToken,
)
from ..schemas import (
    ExternalA2ARequest,
    IntegrationAccessRequest,
    IntegrationTokenRequest,
    JournalQuery,
    NotificationIntegrationRequest,
    NotificationRouteRequest,
)
from ..security import authorized
from ..services.integrations import (
    check_external_http,
    check_tcp_connection,
    delivery_logs,
    external_a2a_info,
    issue_notification_token,
    notification_token_info,
    replace_notification_routes,
    save_external_a2a_agent,
    save_system_connection,
    validate_a2a_connection,
    validate_outbound_credentials,
)

router = APIRouter()

_INTEGRATIONS_URL = "/api/v1/admin/notification-integrations"
NotificationPathId = Annotated[int, Path(ge=1, le=2_147_483_647)]
_EXTERNAL_A2A_URL = _INTEGRATIONS_URL + "/{integration_id}/a2a-agents"


@router.post(_EXTERNAL_A2A_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_external_a2a_agent(
    integration_id: NotificationPathId, req: ExternalA2ARequest
):
    return await save_external_a2a_agent(integration_id, req)


@router.put(_EXTERNAL_A2A_URL + "/{target_id}", dependencies=[Depends(authorized)])
async def update_external_a2a_agent(
    integration_id: NotificationPathId,
    target_id: NotificationPathId,
    req: ExternalA2ARequest,
):
    return await save_external_a2a_agent(integration_id, req, target_id)


@router.delete(
    _EXTERNAL_A2A_URL + "/{target_id}",
    dependencies=[Depends(authorized)],
    status_code=204,
)
async def delete_external_a2a_agent(
    integration_id: NotificationPathId, target_id: NotificationPathId
):
    async with db.Session.begin() as session:
        target = await session.get(ExternalA2AAgent, target_id, with_for_update=True)
        if target is None or target.integration_id != integration_id:
            raise HTTPException(404, "Внешний A2A-агент не найден.")
        await session.delete(target)
    return Response(status_code=204)


@router.get(_INTEGRATIONS_URL, dependencies=[Depends(authorized)])
async def list_notification_integrations():
    async with db.Session() as session:
        rows = await session.execute(
            select(NotificationIntegration, NotificationToken)
            .outerjoin(
                NotificationToken,
                NotificationToken.integration_id == NotificationIntegration.id,
            )
            .order_by(NotificationIntegration.id.desc(), NotificationToken.id.desc())
        )
        result = {}
        for row, token in rows:
            integration = result.setdefault(row.id, {
                "id": row.id,
                "name": row.name,
                "description": row.description,
                "slug": row.slug,
                "protocol": row.protocol,
                "created_at": row.created_at,
                "tokens": [],
                "routes": [],
                "a2a_agents": [],
                "outbound_url": row.outbound_url,
                "outbound_auth_type": row.outbound_auth_type,
                "outbound_token_set": bool(row.outbound_token),
                "a2a_source": row.a2a_source,
                "a2a_confirmation_enabled": row.a2a_confirmation_enabled,
                "a2a_input_enabled": row.a2a_input_enabled,
                "verify_tls": row.verify_tls,
            })
            if token:
                integration["tokens"].append(notification_token_info(token))
        routes = await session.execute(
            select(NotificationRoute, Bot).join(Bot).order_by(Bot.name, Bot.id)
        )
        for route, connection in routes:
            if route.integration_id in result:
                result[route.integration_id]["routes"].append({
                    "bot_id": route.bot_id,
                    "bot_name": connection.name,
                    "chat_ids": route.chat_ids,
                })
        targets = await session.scalars(
            select(ExternalA2AAgent).order_by(
                ExternalA2AAgent.name, ExternalA2AAgent.id
            )
        )
        for target in targets:
            if target.integration_id in result:
                result[target.integration_id]["a2a_agents"].append(
                    external_a2a_info(target)
                )
    return list(result.values())


@router.post(_INTEGRATIONS_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_notification_integration(req: NotificationIntegrationRequest):
    async with db.Session.begin() as session:
        row = NotificationIntegration(
            name=req.name, description=req.description, outbound_auth_type="none"
        )
        session.add(row)
        await save_system_connection(session, row, req)
        if req.routes:
            await replace_notification_routes(session, row.id, req.routes)
    return {"id": row.id}


@router.put(_INTEGRATIONS_URL + "/{integration_id}", dependencies=[Depends(authorized)])
async def update_notification_integration(
    integration_id: NotificationPathId, req: NotificationIntegrationRequest
):
    async with db.Session.begin() as session:
        row = await session.get(NotificationIntegration, integration_id, with_for_update=True)
        if not row:
            raise HTTPException(404, "Integration not found")
        row.name, row.description = req.name, req.description
        await save_system_connection(session, row, req)
        if req.routes is not None:
            await replace_notification_routes(session, row.id, req.routes)
    return {"id": row.id}


@router.patch(
    _INTEGRATIONS_URL + "/{integration_id}/access-token",
    dependencies=[Depends(authorized)],
    status_code=204,
)
async def set_integration_access(
    integration_id: NotificationPathId, req: IntegrationAccessRequest
):
    token = validate_outbound_credentials(req.outbound_auth_type, req.outbound_token)
    async with db.Session.begin() as session:
        row = await session.get(NotificationIntegration, integration_id, with_for_update=True)
        if row is None:
            raise HTTPException(404, "Внешняя система не найдена.")
        row.outbound_auth_type = req.outbound_auth_type
        row.outbound_token = token
        validate_a2a_connection(row)
    return Response(status_code=204)


@router.delete(
    _INTEGRATIONS_URL + "/{integration_id}",
    dependencies=[Depends(authorized)],
    status_code=204,
)
async def delete_notification_integration(integration_id: NotificationPathId):
    async with db.Session.begin() as session:
        row = await session.get(NotificationIntegration, integration_id, with_for_update=True)
        if row is None:
            raise HTTPException(404, "Внешняя система не найдена.")
        await session.delete(row)
    return Response(status_code=204)


@router.post(
    _INTEGRATIONS_URL + "/{integration_id}/check",
    dependencies=[Depends(authorized)],
)
async def check_external_system(integration_id: NotificationPathId):
    async with db.Session() as session:
        row = await session.get(NotificationIntegration, integration_id)
        if row is None:
            raise HTTPException(404, "Внешняя система не найдена.")
        port = await check_tcp_connection(row)
    return {"status": "ok", "port": port}


@router.post(
    _INTEGRATIONS_URL + "/{integration_id}/check-http",
    dependencies=[Depends(authorized)],
)
async def check_external_system_http(integration_id: NotificationPathId):
    async with db.Session() as session:
        row = await session.get(NotificationIntegration, integration_id)
        if row is None:
            raise HTTPException(404, "Внешняя система не найдена.")
    return await check_external_http(row)


@router.put(
    _INTEGRATIONS_URL + "/{integration_id}/routes/{bot_id}",
    dependencies=[Depends(authorized)],
)
async def upsert_notification_route(
    integration_id: NotificationPathId,
    bot_id: uuid.UUID,
    req: NotificationRouteRequest,
):
    async with db.Session.begin() as session:
        if not await session.get(
            NotificationIntegration, integration_id, with_for_update=True
        ):
            raise HTTPException(404, "Integration not found")
        if not await session.get(Bot, bot_id):
            raise HTTPException(404, "BotX connection not found")
        route = await session.get(NotificationRoute, (integration_id, bot_id))
        if not route:
            route = NotificationRoute(integration_id=integration_id, bot_id=bot_id)
            session.add(route)
        route.chat_ids = list(dict.fromkeys(str(chat_id) for chat_id in req.chat_ids))
    return {"bot_id": bot_id, "chat_ids": route.chat_ids}


@router.delete(
    _INTEGRATIONS_URL + "/{integration_id}/routes/{bot_id}",
    dependencies=[Depends(authorized)],
    status_code=204,
)
async def delete_notification_route(
    integration_id: NotificationPathId, bot_id: uuid.UUID
):
    async with db.Session.begin() as session:
        if not await session.get(
            NotificationIntegration, integration_id, with_for_update=True
        ):
            raise HTTPException(404, "Integration not found")
        route = await session.get(NotificationRoute, (integration_id, bot_id))
        if route:
            await session.delete(route)
    return Response(status_code=204)


@router.post(
    _INTEGRATIONS_URL + "/{integration_id}/tokens",
    dependencies=[Depends(authorized)],
    status_code=201,
)
async def create_notification_token(
    integration_id: NotificationPathId,
    response: Response,
    scope: IntegrationTokenRequest | None = None,
):
    async with db.Session.begin() as session:
        if not await session.get(
            NotificationIntegration, integration_id, with_for_update=True
        ):
            raise HTTPException(404, "Integration not found")
        token = await issue_notification_token(
            session, integration_id, scope or IntegrationTokenRequest()
        )
    response.headers["Cache-Control"] = "no-store"
    return token


@router.delete(
    _INTEGRATIONS_URL + "/{integration_id}/tokens/{token_id}",
    dependencies=[Depends(authorized)],
    status_code=204,
)
async def revoke_notification_token(
    integration_id: NotificationPathId, token_id: NotificationPathId
):
    async with db.Session.begin() as session:
        token = await session.get(NotificationToken, token_id, with_for_update=True)
        if not token or token.integration_id != integration_id:
            raise HTTPException(404, "Token not found")
        if token.revoked_at is None:
            token.revoked_at = datetime.now(UTC)
    return Response(status_code=204)


@router.get(
    _INTEGRATIONS_URL + "/{integration_id}/logs",
    dependencies=[Depends(authorized)],
)
async def notification_integration_logs(
    integration_id: NotificationPathId,
    filters: Annotated[JournalQuery, Query()],
):
    async with db.Session() as session:
        if not await session.get(NotificationIntegration, integration_id):
            raise HTTPException(404, "Integration not found")
        return await delivery_logs(
            session,
            filters,
            or_(
                NotificationToken.integration_id == integration_id,
                Job.payload["external_system_id"].as_integer() == integration_id,
            ),
        )
