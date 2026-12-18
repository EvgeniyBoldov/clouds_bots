"""Address internal bots and BotX by slug and remove work-level A2A routing."""

import sqlalchemy as sa
from alembic import op

revision = "0033_chat_bound_credentials"
down_revision = "0032_explicit_a2a_routing"


def upgrade() -> None:
    for table in ("bots", "internal_bots"):
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS slug VARCHAR(64)")
        op.execute(f"UPDATE {table} SET slug = id::text WHERE slug IS NULL")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN slug SET DEFAULT gen_random_uuid()")
        op.alter_column(table, "slug", nullable=False)
        op.execute(f"""
            DO $$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_constraint
                    WHERE conrelid = '{table}'::regclass AND conname = '{table}_slug_key') THEN
                    ALTER TABLE {table} ADD CONSTRAINT {table}_slug_key UNIQUE (slug);
                END IF;
            END $$;
        """)
    op.execute("ALTER TABLE work_requests DROP COLUMN IF EXISTS a2a_system_id")
    op.execute("ALTER TABLE work_requests DROP COLUMN IF EXISTS a2a_url")
    op.alter_column("work_requests", "credentials", nullable=True)
    op.execute("UPDATE work_requests SET parameters = parameters - 'a2a_system_slug' WHERE parameters ? 'a2a_system_slug'")


def downgrade() -> None:
    # The previous code requires a fixed route and credentials for every work.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM work_requests) THEN
                RAISE EXCEPTION 'Downgrade across 0033 would require restoring work-specific A2A routes';
            END IF;
        END $$;
    """)
    op.add_column("work_requests", sa.Column("a2a_system_id", sa.Integer(), nullable=False))
    op.add_column("work_requests", sa.Column("a2a_url", sa.Text(), nullable=False))
    op.alter_column("work_requests", "credentials", nullable=False)
    for table in ("bots", "internal_bots"):
        op.drop_column(table, "slug")
