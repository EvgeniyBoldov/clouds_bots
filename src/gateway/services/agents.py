"""Agent domain rules: serialisation, ownership checks and A2A target wiring.

These helpers operate on a caller-owned session: they never commit and are used
by the admin router inside its own unit of work.
"""
import uuid

from fastapi import HTTPException
from sqlalchemy import delete, select

from ..backend.models import (
    Agent,
    AgentA2ATarget,
    AgentLLM,
    ExternalA2AAgent,
    InternalBot,
    NotificationIntegration,
)
from ..schemas import AgentRequest


def validate_agent_prompt(prompt: str | None) -> str:
    if prompt is None or not prompt.strip() or "\x00" in prompt:
        raise HTTPException(422, "Промпт агента не может быть пустым.")
    return prompt


def agent_author(req: AgentRequest) -> str:
    return (req.author or "").strip()[:100] or "admin"


def agent_info(
    agent: Agent,
    internal_bot: InternalBot | None,
    llm: AgentLLM | None = None,
    **extra,
) -> dict:
    return {
        "id": agent.id,
        "name": agent.name,
        "internal_bot_id": agent.internal_bot_id,
        "botx_id": internal_bot.botx_id if internal_bot else None,
        "llm_id": agent.llm_id,
        "planner_system_id": agent.planner_system_id,
        "llm_name": llm.name if llm else None,
        "llm_connector": llm.connector if llm else None,
        "llm_model": llm.model if llm else None,
        "prompt_revision": agent.prompt_revision,
        "updated_by": agent.updated_by,
        "created_at": agent.created_at,
        "updated_at": agent.updated_at,
        "llm_configured": llm is not None,
        **extra,
    }


async def validate_agent_llm(session, llm_id: int | None) -> None:
    if llm_id is not None and not await session.get(AgentLLM, llm_id):
        raise HTTPException(404, "LLM-подключение не найдено.")


async def replace_agent_targets(session, agent: Agent, target_ids: list[int] | None):
    ids = set(target_ids or [])
    if ids:
        existing = set(await session.scalars(
            select(ExternalA2AAgent.id)
            .where(ExternalA2AAgent.id.in_(ids))
            .with_for_update(read=True),
        ))
        if ids != existing:
            raise HTTPException(422, "Один из выбранных внешних агентов A2A не найден.")
    agent.a2a_targets_configured = target_ids is not None
    await session.execute(delete(AgentA2ATarget).where(AgentA2ATarget.agent_id == agent.id))
    session.add_all(
        AgentA2ATarget(agent_id=agent.id, target_id=target_id) for target_id in sorted(ids)
    )


async def update_agent_routes(session, agent: Agent, req: AgentRequest):
    if "planner_system_id" in req.model_fields_set:
        system_id = req.planner_system_id
        if system_id is not None:
            system = await session.get(NotificationIntegration, system_id)
            if not system or system.protocol == "rest" or not system.outbound_url:
                raise HTTPException(422, "Выберите систему A2A с адресом API.")
            if req.a2a_target_ids:
                raise HTTPException(422, "Выберите планировщик или список исполнителей A2A.")
            agent.planner_system_id = system_id
            await replace_agent_targets(session, agent, None)
            return
        agent.planner_system_id = None
    if "a2a_target_ids" in req.model_fields_set:
        if req.a2a_target_ids is not None:
            agent.planner_system_id = None
        await replace_agent_targets(session, agent, req.a2a_target_ids)


async def agent_target_ids(session, agent: Agent) -> list[int] | None:
    if not agent.a2a_targets_configured:
        return None
    return list(await session.scalars(
        select(AgentA2ATarget.target_id)
        .where(AgentA2ATarget.agent_id == agent.id)
        .order_by(AgentA2ATarget.target_id),
    ))


AGENTS_QUERY = (
    select(Agent, InternalBot, AgentLLM)
    .outerjoin(InternalBot, InternalBot.id == Agent.internal_bot_id)
    .outerjoin(AgentLLM, AgentLLM.id == Agent.llm_id)
)
