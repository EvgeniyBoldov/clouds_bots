"""Add stable external-system slugs and shared A2A connections."""

import sqlalchemy as sa

from alembic import op

revision = "0014_external_system_protocol"
down_revision = "0013_a2a_polling"
branch_labels = None
depends_on = None


def upgrade():
    # A fresh install creates the current model in 0001 before running this revision.
    op.execute("ALTER TABLE notification_integrations ADD COLUMN IF NOT EXISTS slug VARCHAR(64)")
    op.execute("ALTER TABLE notification_integrations ADD COLUMN IF NOT EXISTS protocol VARCHAR(4)")
    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_notification_integrations_slug ON notification_integrations (slug)")
    # 0001 creates today's metadata, while 0019 still reads these historical fields.
    op.execute("ALTER TABLE external_a2a_agents ADD COLUMN IF NOT EXISTS endpoint VARCHAR(2048)")
    op.execute("ALTER TABLE external_a2a_agents ADD COLUMN IF NOT EXISTS token TEXT")
    op.alter_column("external_a2a_agents", "endpoint", existing_type=sa.String(2048), nullable=True)
    op.alter_column("external_a2a_agents", "token", existing_type=sa.Text(), nullable=True)


def downgrade():
    # Materialize shared settings for the older code, which requires both fields.
    op.execute("""
        UPDATE external_a2a_agents AS target
        SET endpoint = system.outbound_url, token = system.outbound_token
        FROM notification_integrations AS system
        WHERE target.integration_id = system.id AND target.endpoint IS NULL
    """)
    op.alter_column("external_a2a_agents", "token", existing_type=sa.Text(), nullable=False)
    op.alter_column("external_a2a_agents", "endpoint", existing_type=sa.String(2048), nullable=False)
    op.drop_index("ix_notification_integrations_slug", table_name="notification_integrations")
    op.drop_column("notification_integrations", "protocol")
    op.drop_column("notification_integrations", "slug")
