"""Sender display names on messages, initiator identity on tasks, and dialog time zones."""

from alembic import op

revision = "0017_sender_names"
down_revision = "0016_llm_auth_profile"
branch_labels = None
depends_on = None


def upgrade():
    # Fresh installs create the current model metadata in 0001.
    for table in ("messages", "agent_messages"):
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS sender_name VARCHAR(200)")
    op.execute("ALTER TABLE agent_conversations ADD COLUMN IF NOT EXISTS initiator_name VARCHAR(200)")
    op.execute("ALTER TABLE agent_conversations ADD COLUMN IF NOT EXISTS timezone VARCHAR(64)")
    op.execute("ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS initiator_name VARCHAR(200)")
    op.execute("ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS initiator_timezone VARCHAR(64)")
    op.execute("ALTER TABLE external_a2a_agents ADD COLUMN IF NOT EXISTS slug VARCHAR(64)")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_external_a2a_agent_slug"
               " ON external_a2a_agents (integration_id, slug)")


def downgrade():
    op.execute("DROP INDEX IF EXISTS uq_external_a2a_agent_slug")
    op.execute("ALTER TABLE external_a2a_agents DROP COLUMN IF EXISTS slug")
    op.drop_column("agent_tasks", "initiator_timezone")
    op.drop_column("agent_tasks", "initiator_name")
    op.drop_column("agent_conversations", "timezone")
    op.drop_column("agent_conversations", "initiator_name")
    op.drop_column("agent_messages", "sender_name")
    op.drop_column("messages", "sender_name")
