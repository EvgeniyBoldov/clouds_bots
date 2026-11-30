"""Allow LLM connections to override the connector's authentication profile."""

from alembic import op

revision = "0016_llm_auth_profile"
down_revision = "0015_bot_test_chats"
branch_labels = None
depends_on = None


def upgrade():
    # Fresh installs create the current model metadata in 0001.
    op.execute("ALTER TABLE agent_llms ADD COLUMN IF NOT EXISTS auth_header_name VARCHAR(128)")
    op.execute("ALTER TABLE agent_llms ADD COLUMN IF NOT EXISTS auth_scheme VARCHAR(6)")


def downgrade():
    op.drop_column("agent_llms", "auth_scheme")
    op.drop_column("agent_llms", "auth_header_name")
