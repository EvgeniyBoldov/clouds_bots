"""Move planner selection to agents and remove the bot-wide fallback."""

from alembic import op

revision = "0032_explicit_a2a_routing"
down_revision = "0031_bot_access_auth_header"


def upgrade() -> None:
    op.execute("""
        ALTER TABLE agents ADD COLUMN IF NOT EXISTS planner_system_id INTEGER
        REFERENCES notification_integrations(id) ON DELETE SET NULL
    """)
    op.execute("""
        UPDATE agents a SET planner_system_id = b.external_system_id
        FROM internal_bots b JOIN notification_integrations s ON s.id = b.external_system_id
        WHERE a.internal_bot_id = b.id AND NOT a.a2a_targets_configured
          AND (s.protocol = 'a2a' OR s.protocol IS NULL)
    """)
    op.drop_column("internal_bots", "external_system_id")


def downgrade() -> None:
    op.execute("""
        ALTER TABLE internal_bots ADD COLUMN external_system_id INTEGER
        REFERENCES notification_integrations(id) ON DELETE SET NULL
    """)
    op.execute("""
        UPDATE internal_bots b SET external_system_id = a.planner_system_id
        FROM agents a WHERE b.id = a.internal_bot_id
    """)
    op.drop_column("agents", "planner_system_id")
