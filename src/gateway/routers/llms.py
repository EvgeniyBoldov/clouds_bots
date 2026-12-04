"""Admin API for LLM connections."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from sqlalchemy import select

from .. import db
from ..backend import agents
from ..backend.models import Agent, AgentLLM
from ..schemas import LLMRequest
from ..security import authorized

router = APIRouter()

_LLMS_URL = "/api/v1/admin/llms"
LLMPathId = Annotated[int, Path(ge=1, le=2_147_483_647)]


def llm_info(record: AgentLLM, **extra) -> dict:
    return {
        "id": record.id,
        "name": record.name,
        "connector": record.connector,
        "connector_name": agents.LLM_CONNECTORS.get(record.connector, record.connector),
        "base_url": record.base_url,
        "model": record.model,
        "has_key": bool(record.api_key),
        "auth_header_name": record.auth_header_name,
        "auth_scheme": record.auth_scheme,
        "verify_tls": record.verify_tls,
        "has_ca_bundle": bool(record.ca_bundle),
        "timeout_seconds": record.timeout_seconds,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        **extra,
    }


def validate_llm_name(req: LLMRequest) -> str:
    name = req.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(422, "Название LLM-подключения не может быть пустым.")
    return name


@router.get(_LLMS_URL, dependencies=[Depends(authorized)])
async def list_llms():
    async with db.Session() as session:
        rows = await session.scalars(select(AgentLLM).order_by(AgentLLM.name, AgentLLM.id))
        used_by: dict[int, list[dict]] = {}
        for llm_id, agent_id, agent_name in await session.execute(
            select(Agent.llm_id, Agent.id, Agent.name).where(Agent.llm_id.isnot(None))
        ):
            used_by.setdefault(llm_id, []).append({"id": agent_id, "name": agent_name})
        return [llm_info(row, agents=used_by.get(row.id, [])) for row in rows]


@router.post(_LLMS_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_llm(req: LLMRequest):
    key = req.api_key.get_secret_value().strip() if req.api_key is not None else ""
    async with db.Session.begin() as session:
        record = AgentLLM(
            name=validate_llm_name(req),
            connector=req.connector or "litellm_http",
            base_url=req.base_url,
            model=req.model,
            api_key=key or None,
            auth_header_name=req.auth_header_name,
            auth_scheme=req.auth_scheme,
            verify_tls=req.verify_tls,
            ca_bundle=req.ca_bundle,
            timeout_seconds=req.timeout_seconds,
        )
        session.add(record)
        await session.flush()
        await session.refresh(record)
        return llm_info(record)


@router.put(_LLMS_URL + "/{llm_id}", dependencies=[Depends(authorized)])
async def update_llm(llm_id: LLMPathId, req: LLMRequest):
    """Edit the connection; the running worker picks the change up on the next pass."""
    async with db.Session.begin() as session:
        record = await session.get(AgentLLM, llm_id, with_for_update=True)
        if record is None:
            raise HTTPException(404, "LLM-подключение не найдено.")
        record.name, record.base_url, record.model = (
            validate_llm_name(req),
            req.base_url,
            req.model,
        )
        if req.connector is not None:
            record.connector = req.connector
        if "auth_header_name" in req.model_fields_set:
            record.auth_header_name = req.auth_header_name
        if "auth_scheme" in req.model_fields_set:
            record.auth_scheme = req.auth_scheme
        if "verify_tls" in req.model_fields_set:
            record.verify_tls = req.verify_tls
        if "ca_bundle" in req.model_fields_set:
            record.ca_bundle = req.ca_bundle
        if "timeout_seconds" in req.model_fields_set:
            record.timeout_seconds = req.timeout_seconds
        key = req.api_key.get_secret_value().strip() if req.api_key is not None else ""
        if req.clear_api_key:
            record.api_key = None
        elif key:
            record.api_key = key
        await session.flush()
        await session.refresh(record)
        return llm_info(record)


@router.delete(_LLMS_URL + "/{llm_id}", dependencies=[Depends(authorized)], status_code=204)
async def delete_llm(llm_id: LLMPathId):
    async with db.Session.begin() as session:
        record = await session.get(AgentLLM, llm_id, with_for_update=True)
        if record is None:
            raise HTTPException(404, "LLM-подключение не найдено.")
        # The FK clears llm_id. The agent needs an explicit new connection before its next pass.
        await session.delete(record)
    return Response(status_code=204)


@router.post(_LLMS_URL + "/{llm_id}/check", dependencies=[Depends(authorized)])
async def check_llm_connection(llm_id: LLMPathId):
    """Send a minimal completion through the runtime adapter; a 429 counts as reachable."""
    async with db.Session() as session:
        record = await session.get(AgentLLM, llm_id)
        if record is None:
            raise HTTPException(404, "LLM-подключение не найдено.")
    return await agents.check_llm(record)
