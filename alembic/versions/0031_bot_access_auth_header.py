"""Allow per-bot API credentials to use a named HTTP header."""

import sqlalchemy as sa
from alembic import op

revision = "0031_bot_access_auth_header"
down_revision = "0030_remove_system_a2a_source"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bot_system_accesses", sa.Column("auth_header_name", sa.String(128)))


def downgrade() -> None:
    op.drop_column("bot_system_accesses", "auth_header_name")
