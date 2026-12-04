"""Background worker lifecycle.

``BaseWorker`` defines the small component contract, ``SupervisedWorker`` adds
crash isolation and ``JobWorker`` owns the gateway's delivery loops. Keeping the
supervision in a base class makes the restart policy explicit and reusable for
future workers (for example a separate portal poller process).
"""
import asyncio
import logging

from sqlalchemy import text

from . import db
from .backend import agents, assignments
from .backend.bot import account_provider
from .backend.chats import reconcile_bot_chats_periodically
from .backend.config import settings
from .runtime.jobs import process_jobs
from .services.bots import load_accounts

logger = logging.getLogger("gateway")

_WORKER_ADVISORY_LOCK = 73412019


class BaseWorker:
    """A long-running component with an explicit ``work`` step."""

    name = "worker"

    async def work(self) -> None:  # pragma: no cover - abstract contract
        raise NotImplementedError

    async def run(self) -> None:  # pragma: no cover - abstract contract
        raise NotImplementedError


class SupervisedWorker(BaseWorker):
    """Restart ``work`` after a crash instead of dying silently."""

    restart_delay_seconds = 5

    async def run(self) -> None:
        while True:
            try:
                await self.work()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Background worker %s crashed; restarting", self.name)
                await asyncio.sleep(
                    max(settings.worker_poll_seconds * self.restart_delay_seconds, 5)
                )


class JobWorker(SupervisedWorker):
    """Own the message, assignment and agent loops for this process."""

    name = "jobs"

    def __init__(self, bot_client):
        self.bot_client = bot_client

    async def work(self) -> None:
        await recover_jobs_and_work(self.bot_client)


class SingleInstanceJobWorker(SupervisedWorker):
    """Run ``JobWorker`` behind a PostgreSQL advisory lock during blue-green overlap."""

    name = "jobs-singleton"

    def __init__(self, bot_client):
        self.worker = JobWorker(bot_client)

    async def work(self) -> None:
        if db.engine.dialect.name != "postgresql":
            await self.worker.run()
            return
        # Keep the advisory lock on a dedicated connection until the worker is cancelled.
        async with db.engine.connect() as connection:
            while not await connection.scalar(
                text(f"SELECT pg_try_advisory_lock({_WORKER_ADVISORY_LOCK})")
            ):
                await asyncio.sleep(settings.worker_poll_seconds)
            try:
                await self.worker.run()
            finally:
                try:
                    await connection.execute(
                        text(f"SELECT pg_advisory_unlock({_WORKER_ADVISORY_LOCK})")
                    )
                except Exception:
                    # The lock disappears with the connection anyway; never mask
                    # the cancellation/error that brought us here.
                    logger.warning(
                        "Could not release the worker advisory lock", exc_info=True
                    )


class CredentialSyncWorker(SupervisedWorker):
    """Propagate BotX credential changes to every replica's in-memory snapshot.

    The admin API publishes changes to the process that served the request; this
    loop reloads the committed snapshot so ingress on the other replicas sees the
    new secret without a restart.
    """

    name = "credentials"

    async def work(self) -> None:
        while True:
            await asyncio.sleep(settings.credential_sync_seconds)
            async with db.Session() as session:
                accounts = await load_accounts(session)
            account_provider.replace_all(accounts)


async def recover_jobs_and_work(bot_client):
    async with db.Session.begin() as session:
        # Jobs that were mid-flight restart immediately: their retry delay
        # belonged to the previous process.
        await session.execute(text(
            "UPDATE jobs SET status='pending', retry_at=NULL WHERE status='processing'"
        ))
    async with asyncio.TaskGroup() as workers:
        workers.create_task(process_jobs(bot_client))
        workers.create_task(assignments.poll_portal_runs(db.Session, bot_client))
        workers.create_task(reconcile_bot_chats_periodically(db.Session))
        workers.create_task(agents.run_agent_worker(db.Session, bot_client))


async def job_worker(bot_client):
    """Backward-compatible entry point for the singleton job worker."""
    await SingleInstanceJobWorker(bot_client).run()


async def supervise_worker(bot_client):
    """Backward-compatible entry point used by tests and older integrations."""
    await JobWorker(bot_client).run()
