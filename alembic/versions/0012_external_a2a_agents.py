"""Register external A2A agents and bind them to local agents."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from gateway.backend.models import AgentA2ATarget, Base, ExternalA2AAgent

revision = "0012_external_a2a_agents"
down_revision = "0011_agents"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "a2a_targets_configured" not in {col["name"] for col in inspector.get_columns("agents")}:
        op.add_column("agents", sa.Column("a2a_targets_configured", sa.Boolean(), nullable=False,
                                          server_default=sa.false()))
    if "a2a_target" not in {col["name"] for col in inspector.get_columns("agent_tasks")}:
        op.add_column("agent_tasks", sa.Column("a2a_target", JSONB()))
    Base.metadata.create_all(bind, tables=[ExternalA2AAgent.__table__, AgentA2ATarget.__table__])


def downgrade():
    Base.metadata.drop_all(op.get_bind(), tables=[AgentA2ATarget.__table__, ExternalA2AAgent.__table__])
    op.drop_column("agent_tasks", "a2a_target")
    op.drop_column("agents", "a2a_targets_configured")
