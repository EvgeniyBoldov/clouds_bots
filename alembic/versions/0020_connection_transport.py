"""Store LLM and external-system transport settings on their connections."""

from alembic import op

revision = "0020_connection_transport"
down_revision = "0019_a2a_source"
branch_labels = None
depends_on = None


def upgrade():
    # A fresh installation may already have these columns from the ORM metadata.
    op.execute("ALTER TABLE agent_llms ADD COLUMN IF NOT EXISTS verify_tls BOOLEAN NOT NULL DEFAULT true")
    op.execute("ALTER TABLE agent_llms ADD COLUMN IF NOT EXISTS ca_bundle TEXT")
    op.execute("ALTER TABLE agent_llms ADD COLUMN IF NOT EXISTS timeout_seconds INTEGER NOT NULL DEFAULT 60")
    op.execute("ALTER TABLE notification_integrations ADD COLUMN IF NOT EXISTS verify_tls BOOLEAN NOT NULL DEFAULT true")


def downgrade():
    op.drop_column("notification_integrations", "verify_tls")
    op.drop_column("agent_llms", "timeout_seconds")
    op.drop_column("agent_llms", "ca_bundle")
    op.drop_column("agent_llms", "verify_tls")
