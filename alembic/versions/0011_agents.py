"""Agents: model connections, versioned prompts, dialog events, passes, A2A tasks, results
and delivery actions.

Fresh installations already receive these tables from the initial metadata in 0001;
like 0007, this revision creates each table only when it is missing. Tables are created
together so the metadata's dependency order puts ``agent_llms`` before the agents that
reference it.
"""
from alembic import op

from gateway.backend.models import (
    Agent,
    AgentAction,
    AgentConversation,
    AgentEvent,
    AgentLLM,
    AgentMessage,
    AgentPass,
    AgentPromptRevision,
    AgentResult,
    AgentTask,
    Base,
)

revision = "0011_agents"
down_revision = "0010_entity_delete_cascades"
branch_labels = None
depends_on = None

_TABLES = (
    AgentLLM.__table__,
    Agent.__table__,
    AgentPromptRevision.__table__,
    AgentConversation.__table__,
    AgentEvent.__table__,
    AgentPass.__table__,
    AgentMessage.__table__,
    AgentTask.__table__,
    AgentResult.__table__,
    AgentAction.__table__,
)


def upgrade():
    Base.metadata.create_all(op.get_bind(), tables=list(_TABLES), checkfirst=True)


def downgrade():
    Base.metadata.drop_all(op.get_bind(), tables=list(_TABLES), checkfirst=True)
