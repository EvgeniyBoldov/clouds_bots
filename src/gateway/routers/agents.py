"""Admin API for agents, prompts, journals and task retries."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from sqlalchemy import func, select

from .. import db
from ..backend import agents
from ..backend.models import (
    Agent,
    AgentA2ATarget,
    AgentAction,
    AgentConversation,
    AgentEvent,
    AgentLLM,
    AgentPromptRevision,
    AgentTask,
    InternalBot,
)
from ..schemas import AgentRequest, JournalQuery
from ..security import authorized
from ..services.agents import (
    AGENTS_QUERY,
    agent_author,
    agent_info,
    agent_target_ids,
    replace_agent_targets,
    validate_agent_bot,
    validate_agent_llm,
    validate_agent_prompt,
    validate_agent_system,
)

router = APIRouter()

_AGENTS_URL = "/api/v1/admin/agents"
AgentPathId = Annotated[int, Path(ge=1, le=2_147_483_647)]


@router.get(_AGENTS_URL, dependencies=[Depends(authorized)])
async def list_agents():
    async with db.Session() as session:
        rows = await session.execute(AGENTS_QUERY.order_by(Agent.name, Agent.id))
        targets: dict[int, list[int]] = {}
        for agent_id, target_id in await session.execute(
            select(AgentA2ATarget.agent_id, AgentA2ATarget.target_id)
            .order_by(AgentA2ATarget.target_id)
        ):
            targets.setdefault(agent_id, []).append(target_id)
        return [
            agent_info(
                agent,
                internal_bot,
                llm,
                a2a_target_ids=(
                    targets.get(agent.id, []) if agent.a2a_targets_configured else None
                ),
            )
            for agent, internal_bot, llm in rows
        ]


@router.post(_AGENTS_URL, dependencies=[Depends(authorized)], status_code=201)
async def create_agent(req: AgentRequest):
    name = req.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(422, "Название агента не может быть пустым.")
    prompt = validate_agent_prompt(req.prompt)
    async with db.Session.begin() as session:
        await validate_agent_bot(session, req.internal_bot_id)
        await validate_agent_llm(session, req.llm_id)
        await validate_agent_system(session, req.external_system_id)
        agent = Agent(
            name=name,
            internal_bot_id=req.internal_bot_id,
            llm_id=req.llm_id,
            external_system_id=req.external_system_id,
            prompt=prompt,
            prompt_revision=1,
            updated_by=agent_author(req),
        )
        session.add(agent)
        await session.flush()
        await replace_agent_targets(session, agent, req.a2a_target_ids)
        session.add(AgentPromptRevision(
            agent_id=agent.id,
            revision=1,
            prompt=prompt,
            author=agent.updated_by,
        ))
        await session.flush()
        await session.refresh(agent)
        return agent_info(
            agent,
            await session.get(InternalBot, agent.internal_bot_id)
            if agent.internal_bot_id
            else None,
            await session.get(AgentLLM, agent.llm_id) if agent.llm_id else None,
            a2a_target_ids=await agent_target_ids(session, agent),
        )


@router.get(_AGENTS_URL + "/{agent_id}", dependencies=[Depends(authorized)])
async def get_agent(agent_id: AgentPathId):
    async with db.Session() as session:
        row = (await session.execute(AGENTS_QUERY.where(Agent.id == agent_id))).first()
        if row is None:
            raise HTTPException(404, "Агент не найден.")
        agent, internal_bot, llm = row
        dialogs = select(AgentConversation.conversation_id).where(
            AgentConversation.agent_id == agent_id
        )
        open_tasks = await session.scalar(
            select(func.count()).select_from(AgentTask).where(
                AgentTask.conversation_id.in_(dialogs),
                AgentTask.status.in_(["pending", "submitted"]),
            )
        )
        pending_events = await session.scalar(
            select(func.count()).select_from(AgentEvent).where(
                AgentEvent.conversation_id.in_(dialogs),
                AgentEvent.status.in_(["pending", "processing"]),
            )
        )
        conversations = await session.scalar(
            select(func.count()).select_from(AgentConversation).where(
                AgentConversation.agent_id == agent_id,
            )
        )
        return agent_info(
            agent,
            internal_bot,
            llm,
            prompt=agent.prompt,
            a2a_target_ids=await agent_target_ids(session, agent),
            open_tasks=open_tasks or 0,
            pending_events=pending_events or 0,
            conversations=conversations or 0,
        )


@router.get(_AGENTS_URL + "/{agent_id}/revisions", dependencies=[Depends(authorized)])
async def list_prompt_revisions(
    agent_id: AgentPathId,
    before: int | None = Query(default=None, ge=1, le=2_147_483_647),
):
    query = select(
        AgentPromptRevision.revision, AgentPromptRevision.author, AgentPromptRevision.created_at,
    ).where(AgentPromptRevision.agent_id == agent_id)
    if before is not None:
        query = query.where(AgentPromptRevision.revision < before)
    async with db.Session() as session:
        if not await session.get(Agent, agent_id):
            raise HTTPException(404, "Агент не найден.")
        rows = (await session.execute(query.order_by(AgentPromptRevision.revision.desc()).limit(51))).all()
    return {
        "entries": [{"revision": row.revision, "author": row.author, "created_at": row.created_at} for row in rows[:50]],
        "next_before": rows[49].revision if len(rows) > 50 else None,
    }


@router.get(_AGENTS_URL + "/{agent_id}/revisions/{revision}", dependencies=[Depends(authorized)])
async def read_prompt_revision(agent_id: AgentPathId, revision: AgentPathId):
    async with db.Session() as session:
        row = await session.get(AgentPromptRevision, (agent_id, revision))
        if row is None:
            raise HTTPException(404, "Ревизия промпта не найдена.")
        return {"revision": row.revision, "prompt": row.prompt}


@router.put(_AGENTS_URL + "/{agent_id}", dependencies=[Depends(authorized)])
async def update_agent(agent_id: AgentPathId, req: AgentRequest):
    """Update the agent record; a prompt change requires the revision the editor loaded."""
    name = req.name.strip()
    if not name or "\x00" in name:
        raise HTTPException(422, "Название агента не может быть пустым.")
    changes_prompt = "prompt" in req.model_fields_set
    if changes_prompt:
        if req.expected_revision is None:
            raise HTTPException(422, "Укажите ожидаемую ревизию промпта.")
        validate_agent_prompt(req.prompt)
    async with db.Session.begin() as session:
        agent = await session.get(Agent, agent_id, with_for_update=True)
        if agent is None:
            raise HTTPException(404, "Агент не найден.")
        await validate_agent_bot(session, req.internal_bot_id, agent_id)
        await validate_agent_llm(session, req.llm_id)
        await validate_agent_system(session, req.external_system_id)
        if changes_prompt:
            if req.expected_revision != agent.prompt_revision:
                raise HTTPException(409, detail={
                    "code": "revision_conflict",
                    "message": "Промпт уже изменён. Загрузите актуальную версию.",
                    "current_revision": agent.prompt_revision,
                    "current_prompt": agent.prompt,
                })
            agent.prompt = req.prompt
            agent.prompt_revision += 1
            agent.updated_by = agent_author(req)
            session.add(AgentPromptRevision(
                agent_id=agent.id,
                revision=agent.prompt_revision,
                prompt=req.prompt,
                author=agent.updated_by,
            ))
        bot_changed = req.internal_bot_id != agent.internal_bot_id
        agent.name, agent.internal_bot_id = name, req.internal_bot_id
        agent.llm_id, agent.external_system_id = req.llm_id, req.external_system_id
        await replace_agent_targets(session, agent, req.a2a_target_ids)
        if bot_changed:
            # Dialogs of the previous bot keep their history, but their timers must not fire
            # into a bot the agent no longer serves.
            await agents.stale_conversation_timers(session, agent_id, req.internal_bot_id)
        await session.flush()
        # updated_at is server-generated and expired after the write.
        await session.refresh(agent)
        return agent_info(
            agent,
            await session.get(InternalBot, agent.internal_bot_id)
            if agent.internal_bot_id
            else None,
            await session.get(AgentLLM, agent.llm_id) if agent.llm_id else None,
            a2a_target_ids=await agent_target_ids(session, agent),
        )


@router.delete(_AGENTS_URL + "/{agent_id}", dependencies=[Depends(authorized)], status_code=204)
async def delete_agent(agent_id: AgentPathId):
    async with db.Session.begin() as session:
        agent = await session.get(Agent, agent_id, with_for_update=True)
        if agent is None:
            raise HTTPException(404, "Агент не найден.")
        await session.delete(agent)
    return Response(status_code=204)


@router.get(_AGENTS_URL + "/{agent_id}/journal", dependencies=[Depends(authorized)])
async def agent_journal(
    agent_id: AgentPathId,
    filters: Annotated[JournalQuery, Query()],
):
    async with db.Session() as session:
        if not await session.get(Agent, agent_id):
            raise HTTPException(404, "Агент не найден.")
        return await agents.agent_journal(
            session, agent_id, filters.before_id, filters.limit,
            reference=filters.reference, status=filters.status, kind=filters.kind,
            since=filters.since, until=filters.until,
        )


@router.get(_AGENTS_URL + "/{agent_id}/tasks", dependencies=[Depends(authorized)])
async def agent_tasks(agent_id: AgentPathId):
    async with db.Session() as session:
        if not await session.get(Agent, agent_id):
            raise HTTPException(404, "Агент не найден.")
        rows = await session.execute(
            select(AgentTask, AgentConversation.chat_id)
            .join(
                AgentConversation,
                AgentConversation.conversation_id == AgentTask.conversation_id,
            )
            .where(AgentConversation.agent_id == agent_id)
            .order_by(AgentTask.id.desc())
            .limit(50)
        )
        return [{
            "id": task.id,
            "task_id": task.task_id,
            "status": task.status,
            "text": task.text,
            "initiator_huid": task.initiator_huid,
            "chat_id": str(chat_id),
            "created_at": task.created_at,
            "delivered_at": task.delivered_at,
            "finished_at": task.finished_at,
            "result": task.result,
            "a2a_target": agents.target_label(task.a2a_target),
        } for task, chat_id in rows]


@router.post(
    _AGENTS_URL + "/{agent_id}/actions/{action_id}/retry",
    dependencies=[Depends(authorized)],
)
async def retry_agent_action(agent_id: AgentPathId, action_id: AgentPathId):
    async with db.Session.begin() as session:
        if not await session.get(Agent, agent_id):
            raise HTTPException(404, "Агент не найден.")
        action = await session.scalar(
            select(AgentAction)
            .join(
                AgentConversation,
                AgentConversation.conversation_id == AgentAction.conversation_id,
            )
            .where(
                AgentAction.id == action_id,
                AgentConversation.agent_id == agent_id,
            )
        )
        if action is None:
            raise HTTPException(404, "Действие не найдено.")
        await agents.retry_action(session, action_id)
    return {"status": "pending"}


@router.post(
    _AGENTS_URL + "/{agent_id}/events/{event_id}/retry",
    dependencies=[Depends(authorized)],
)
async def retry_agent_event(agent_id: AgentPathId, event_id: AgentPathId):
    async with db.Session.begin() as session:
        if not await session.get(Agent, agent_id):
            raise HTTPException(404, "Агент не найден.")
        event = await session.scalar(
            select(AgentEvent)
            .join(
                AgentConversation,
                AgentConversation.conversation_id == AgentEvent.conversation_id,
            )
            .where(
                AgentEvent.id == event_id,
                AgentConversation.agent_id == agent_id,
            )
        )
        if event is None:
            raise HTTPException(404, "Событие не найдено.")
        await agents.retry_event(session, event_id)
    return {"status": "pending"}
