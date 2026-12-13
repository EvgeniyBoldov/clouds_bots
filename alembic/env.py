import asyncio
from functools import partial

from alembic.runtime.migration import RevisionStep
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from gateway.backend.config import settings
from gateway.backend.models import Base

config = context.config
config.set_main_option("sqlalchemy.url", settings.database_url)
target_metadata = Base.metadata

def guarded_migrations(plan, revisions, migration_context):
    """Wrap Alembic's migration plan with data-loss guards before destructive steps.

    The checks run inside the migration transaction and take a table lock, so a
    running gateway cannot add matching rows between the check and the DDL.
    ``tests/test_migrations.py`` covers the offline SQL and, with a real
    PostgreSQL URL, the online downgrade path.
    """
    # Check the actual migration plan, including relative and offline downgrades.
    for step in plan(revisions, migration_context):
        if not isinstance(step, RevisionStep) or not step.is_downgrade:
            yield step
            continue
        if step.revision.revision == "0025_dialog_context":
            migration_context.execute(
                "LOCK TABLE agent_conversations, agent_events, agent_tasks, agent_actions IN ACCESS EXCLUSIVE MODE"
            )
            migration_context.execute("""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM agent_events e JOIN agent_conversations c USING (conversation_id)
                        WHERE e.context_version <> c.context_version AND e.status IN ('pending', 'processing')
                    ) OR EXISTS (
                        SELECT 1 FROM agent_tasks t JOIN agent_conversations c USING (conversation_id)
                        WHERE t.context_version <> c.context_version
                          AND t.status IN ('pending', 'submitted', 'poll_failed')
                    ) OR EXISTS (
                        SELECT 1 FROM agent_actions a
                        JOIN agent_passes p ON p.id = a.pass_id
                        JOIN agent_events e ON e.id = p.event_id
                        JOIN agent_conversations c ON c.conversation_id = a.conversation_id
                        WHERE e.context_version <> c.context_version AND a.status IN ('pending', 'processing')
                    ) THEN
                        RAISE EXCEPTION 'Downgrade across 0025 would reactivate work from a reset dialog';
                    END IF;
                END
                $$
            """.strip())
        if step.revision.revision == "0024_a2a_input":
            migration_context.execute("LOCK TABLE agent_tasks, agent_confirmations IN ACCESS EXCLUSIVE MODE")
            migration_context.execute("""
                DO $$
                BEGIN
                    IF EXISTS (SELECT 1 FROM agent_confirmations WHERE response_type = 'text')
                       OR EXISTS (SELECT 1 FROM agent_tasks WHERE allow_input
                                  AND status IN ('pending', 'submitted', 'poll_failed')) THEN
                        RAISE EXCEPTION 'Downgrade across 0024 would discard A2A text interactions';
                    END IF;
                END
                $$
            """.strip())
        yield step

def configure(**kwargs):
    """Install ``guarded_migrations`` around Alembic's own plan.

    Alembic passes its plan through the ``fn`` environment option, which lands in
    ``EnvironmentContext.context_opts`` (constructor kwargs) and then in
    ``MigrationContext.opts`` — not in ``configure(**kwargs)`` itself. The first
    call builds the context so ``opts["fn"]`` is readable; the second one
    replaces it with the guarded wrapper. Keep both calls in sync when
    ``context.configure`` parameters change.
    """
    context.configure(**kwargs)
    plan = context.get_context().opts.get("fn")
    if plan is not None:
        context.configure(**kwargs, fn=partial(guarded_migrations, plan))

def run_migrations_offline():
    configure(url=settings.database_url, target_metadata=target_metadata, literal_binds=True,
              dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()

def do_run_migrations(connection):
    configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()

async def run_migrations_online():
    connectable = async_engine_from_config(config.get_section(config.config_ini_section), prefix="sqlalchemy.", poolclass=pool.NullPool)
    try:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()

if context.is_offline_mode(): run_migrations_offline()
else: asyncio.run(run_migrations_online())
