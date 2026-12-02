# Migration rules

- **Never edit a revision that has been applied anywhere.** A revision ID is a
  contract: the same ID must always produce the same schema. Change the schema
  with a new revision.
- Revision `0001_initial` and a few early revisions build tables from
  `gateway.backend.models` metadata. That keeps fresh installs working but means the
  chain is not a literal history. New revisions must be written as explicit
  `op.*` operations.
- Every revision needs a working `downgrade()`. CI runs
  `alembic upgrade head && alembic check && alembic downgrade base &&
  alembic upgrade head` against PostgreSQL, so a broken downgrade or model
  drift fails the pipeline.
- `alembic check` compares the migrated schema with the ORM metadata. When it
  reports a diff, add a new revision instead of changing existing ones.
