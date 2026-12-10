"""Persist A2A confirmation settings, pauses and decisions."""

import sqlalchemy as sa

from alembic import op

revision = "0023_a2a_confirmations"
down_revision = "0022_retention"
branch_labels = None
depends_on = None


def upgrade():
    # Revision 0001 uses current metadata on fresh installations.
    op.execute("ALTER TABLE notification_integrations ADD COLUMN IF NOT EXISTS "
               "a2a_confirmation_enabled BOOLEAN NOT NULL DEFAULT false")
    op.execute("ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS allow_confirmation BOOLEAN NOT NULL DEFAULT false")
    op.execute("ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS confirmation_endpoint TEXT")
    op.execute("ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS confirmation_bearer TEXT")
    op.create_table(
        "agent_confirmations",
        sa.Column("task_id", sa.String(255), sa.ForeignKey("agent_tasks.task_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("pause_id", sa.Uuid(), primary_key=True),
        sa.Column("external_system_id", sa.Integer(), nullable=False),
        sa.Column("bot_id", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.Uuid(), nullable=False),
        sa.Column("initiator_huid", sa.String(200), nullable=False),
        sa.Column("question_message_id", sa.Uuid()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.Column("decision_event_id", sa.Uuid()),
        sa.Column("decision_value", sa.Boolean()),
        sa.Column("decision_finished_at", sa.DateTime(timezone=True)),
        if_not_exists=True,
    )
    op.create_index(
        "ix_agent_confirmations_question", "agent_confirmations", ["bot_id", "chat_id", "question_message_id"],
        unique=True, if_not_exists=True,
    )


def downgrade():
    op.drop_table("agent_confirmations")
    op.drop_column("agent_tasks", "confirmation_bearer")
    op.drop_column("agent_tasks", "confirmation_endpoint")
    op.drop_column("agent_tasks", "allow_confirmation")
    op.drop_column("notification_integrations", "a2a_confirmation_enabled")
