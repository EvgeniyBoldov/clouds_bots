"""Scope external credentials to internal bots."""
import sqlalchemy as sa
from alembic import op

revision = "0028_bot_system_access"
down_revision = "0027_chat_history_resets"


def upgrade():
    for field in ("a2a_confirmation_enabled", "a2a_input_enabled"):
        op.execute(f"ALTER TABLE internal_bots ADD COLUMN IF NOT EXISTS {field} BOOLEAN")
    op.execute("ALTER TABLE agents ADD COLUMN IF NOT EXISTS external_system_id INTEGER")
    op.create_table(
        "bot_system_accesses",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("internal_bot_id", sa.UUID(), sa.ForeignKey("internal_bots.id", ondelete="CASCADE"), nullable=False),
        sa.Column("system_id", sa.Integer(), sa.ForeignKey("notification_integrations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("auth_type", sa.String(16), nullable=False),
        sa.Column("token", sa.Text()),
        sa.Column("source", sa.String(97)),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("internal_bot_id", "system_id"),
    )
    # Copy ciphertext verbatim, including routes of outstanding jobs.
    op.execute("""
        WITH routes(bot_id, system_id) AS (
            SELECT id, external_system_id FROM internal_bots
            UNION SELECT internal_bot_id, external_system_id FROM agents
            UNION SELECT a.internal_bot_id, t.integration_id FROM agents a
                JOIN agent_a2a_targets r ON r.agent_id = a.id
                JOIN external_a2a_agents t ON t.id = r.target_id
            UNION SELECT internal_bot_id, external_system_id FROM agent_tasks
            UNION SELECT internal_bot_id, external_system_id FROM kopatych_runs
            UNION SELECT b.id, s.id FROM internal_bots b CROSS JOIN notification_integrations s
                WHERE b.template_id = 'example' AND s.slug IN ('status-api', 'pochemuchka')
        )
        INSERT INTO bot_system_accesses (internal_bot_id, system_id, auth_type, token, source, enabled)
        SELECT b.id, s.id, s.outbound_auth_type, s.outbound_token, s.a2a_source, true
        FROM routes r JOIN internal_bots b ON b.id = r.bot_id
        JOIN notification_integrations s ON s.id = r.system_id WHERE s.outbound_url IS NOT NULL
    """)
    op.execute("""
        UPDATE internal_bots b SET
            a2a_confirmation_enabled = flags.confirmation,
            a2a_input_enabled = flags.input_enabled
        FROM (
            SELECT a.internal_bot_id, bool_or(s.a2a_confirmation_enabled) AS confirmation,
                   bool_or(s.a2a_input_enabled) AS input_enabled
            FROM bot_system_accesses a JOIN notification_integrations s ON s.id = a.system_id
            GROUP BY a.internal_bot_id
        ) flags WHERE b.id = flags.internal_bot_id
    """)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM external_a2a_agents WHERE endpoint IS NOT NULL OR token IS NOT NULL)
            THEN RAISE EXCEPTION 'Move individual A2A endpoints to systems before upgrading';
            END IF;
            IF EXISTS (SELECT 1 FROM notification_integrations s WHERE outbound_token IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM bot_system_accesses a WHERE a.system_id = s.id))
            THEN RAISE EXCEPTION 'Assign systems with outbound credentials to bots before upgrading';
            END IF;
        END $$
    """)
    op.execute("""
        UPDATE internal_bots b SET external_system_id = a.external_system_id
        FROM agents a WHERE a.internal_bot_id = b.id AND a.external_system_id IS NOT NULL
    """)
    op.drop_column("agents", "external_system_id")
    for field in ("endpoint", "token", "a2a_source"):
        op.drop_column("external_a2a_agents", field)
    for field in ("outbound_token", "outbound_auth_type", "a2a_confirmation_enabled", "a2a_input_enabled"):
        op.drop_column("notification_integrations", field)


def downgrade():
    op.add_column("agents", sa.Column("external_system_id", sa.Integer(),
                                     sa.ForeignKey("notification_integrations.id", ondelete="SET NULL")))
    op.add_column("external_a2a_agents", sa.Column("endpoint", sa.String(2048)))
    op.add_column("external_a2a_agents", sa.Column("token", sa.Text()))
    op.add_column("external_a2a_agents", sa.Column("a2a_source", sa.String(97)))
    op.create_unique_constraint("uq_external_a2a_agent_route", "external_a2a_agents", ["integration_id", "endpoint"])
    table = "notification_integrations"
    op.add_column(table, sa.Column("outbound_token", sa.Text()))
    op.add_column(table, sa.Column("outbound_auth_type", sa.String(16), nullable=False, server_default="none"))
    for field in ("a2a_confirmation_enabled", "a2a_input_enabled"):
        op.add_column(table, sa.Column(field, sa.Boolean(), nullable=False, server_default=sa.false()))
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT system_id FROM bot_system_accesses GROUP BY system_id
                HAVING count(DISTINCT (auth_type, token, enabled, source)) > 1)
            THEN RAISE EXCEPTION 'Cannot merge different bot credentials';
            END IF;
        END $$
    """)
    op.execute("""
        UPDATE notification_integrations s SET outbound_auth_type = a.auth_type, outbound_token = a.token,
            a2a_confirmation_enabled = coalesce(b.a2a_confirmation_enabled, false),
            a2a_input_enabled = coalesce(b.a2a_input_enabled, false)
        FROM bot_system_accesses a JOIN internal_bots b ON b.id = a.internal_bot_id
        WHERE s.id = a.system_id AND a.enabled
    """)
    op.drop_table("bot_system_accesses")
    for field in ("a2a_confirmation_enabled", "a2a_input_enabled"):
        op.drop_column("internal_bots", field)
