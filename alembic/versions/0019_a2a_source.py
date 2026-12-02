"""Keep legacy A2A source IDs on their connections."""

from sqlalchemy import column, table, text

from alembic import op
from gateway.backend.config import settings

revision = "0019_a2a_source"
down_revision = "0018_jobs_retry_at"
branch_labels = None
depends_on = None


def upgrade():
    # Fresh installs create the current model metadata in 0001.
    op.execute("ALTER TABLE notification_integrations ADD COLUMN IF NOT EXISTS a2a_source VARCHAR(97)")
    op.execute("ALTER TABLE external_a2a_agents ADD COLUMN IF NOT EXISTS a2a_source VARCHAR(97)")
    source = op.inline_literal(f"clouds:{settings.kopatych_connector_id}")
    systems = table("notification_integrations", column("a2a_source"))
    op.execute(systems.update().where(text("""
        (protocol IS NULL OR protocol = 'a2a') AND outbound_url IS NOT NULL
          AND LEFT(COALESCE(outbound_token, ''), 8) <> 'mlp_int_'
    """)).values(a2a_source=source))
    agents = table("external_a2a_agents", column("a2a_source"))
    op.execute(agents.update().where(text("""
        endpoint IS NOT NULL AND LEFT(COALESCE(token, ''), 8) <> 'mlp_int_'
    """)).values(a2a_source=source))


def downgrade():
    op.execute("ALTER TABLE external_a2a_agents DROP COLUMN IF EXISTS a2a_source")
    op.execute("ALTER TABLE notification_integrations DROP COLUMN IF EXISTS a2a_source")
