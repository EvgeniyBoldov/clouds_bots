"""Keep directory names and email addresses for bot access grants."""

from alembic import op

revision = "0029_grant_directory_profile"
down_revision = "0028_bot_system_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE user_grants ADD COLUMN IF NOT EXISTS display_name VARCHAR(200)")
    op.execute("ALTER TABLE user_grants ADD COLUMN IF NOT EXISTS email VARCHAR(320)")
    op.execute("""
        WITH latest_names AS (
            SELECT DISTINCT ON (g.id) g.id, left(trim(m.sender_name), 200) AS display_name
            FROM user_grants g
            JOIN internal_bots b ON b.id = g.internal_bot_id
            JOIN messages m ON m.bot_id = b.botx_id AND m.sender_id = g.user_id
            WHERE m.direction = 'incoming' AND trim(m.sender_name) <> ''
            ORDER BY g.id, m.created_at DESC, m.id DESC
        )
        UPDATE user_grants g SET display_name = n.display_name
        FROM latest_names n
        WHERE g.id = n.id AND g.display_name IS NULL
    """)


def downgrade() -> None:
    op.drop_column("user_grants", "email")
    op.drop_column("user_grants", "display_name")
