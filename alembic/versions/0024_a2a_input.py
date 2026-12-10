"""Enable opt-in text responses to A2A pauses."""

from alembic import op

revision = "0024_a2a_input"
down_revision = "0023_a2a_confirmations"
branch_labels = None
depends_on = None


def upgrade():
    # Revision 0001 creates current ORM columns on a fresh installation.
    op.execute("ALTER TABLE notification_integrations ADD COLUMN IF NOT EXISTS "
               "a2a_input_enabled BOOLEAN NOT NULL DEFAULT false")
    op.execute("ALTER TABLE agent_tasks ADD COLUMN IF NOT EXISTS allow_input BOOLEAN NOT NULL DEFAULT false")
    op.execute("ALTER TABLE agent_confirmations ADD COLUMN IF NOT EXISTS "
               "response_type VARCHAR(8) NOT NULL DEFAULT 'boolean'")
    op.execute("ALTER TABLE agent_confirmations ADD COLUMN IF NOT EXISTS decision_text TEXT")


def downgrade():
    op.execute("DELETE FROM agent_confirmations WHERE response_type = 'text'")
    op.drop_column("agent_confirmations", "decision_text")
    op.drop_column("agent_confirmations", "response_type")
    op.drop_column("agent_tasks", "allow_input")
    op.drop_column("notification_integrations", "a2a_input_enabled")
