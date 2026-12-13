"""Background worker lifecycle.

``BaseWorker`` defines the small component contract, ``SupervisedWorker`` adds
crash isolation and ``JobWorker`` owns the gateway's delivery loops. Keeping the
supervision in a base class makes the restart policy explicit and reusable for
future workers (for example a separate portal poller process).
"""
import asyncio
import logging
from uuid import UUID

from sqlalchemy import select, text

from . import db
from .backend import agents, assignments, metrics
from .backend.bot import account_provider
from .backend.chats import reconcile_bot_chats_periodically
from .backend.config import settings
from .backend.models import Job, WorkRequest
from .runtime.jobs import process_jobs, terminal_job_payload
from .runtime.retention import cleanup_inbound_events_periodically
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
    """Restart ``work`` after a crash with backoff and a visible failure gauge."""

    restart_delay_seconds = 5
    max_restart_delay_seconds = 300
    failed_after_restarts = 10

    def _restart_delay(self, failures: int) -> float:
        backoff = settings.worker_poll_seconds * self.restart_delay_seconds * 2 ** min(failures - 1, 8)
        return min(max(backoff, 5), self.max_restart_delay_seconds)

    async def run(self) -> None:
        failures = 0
        while True:
            try:
                await self.work()
                failures = 0
                metrics.worker_recovered(self.name)
            except asyncio.CancelledError:
                raise
            except Exception:
                failures += 1
                metrics.worker_restarted(self.name)
                if failures >= self.failed_after_restarts:
                    metrics.worker_failed(self.name)
                    if failures == self.failed_after_restarts:
                        logger.critical(
                            "Background worker %s failed %d times in a row; "
                            "check the configuration and database",
                            self.name,
                            failures,
                        )
                logger.exception("Background worker %s crashed; restarting", self.name)
                await asyncio.sleep(self._restart_delay(failures))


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

            async def monitor_lock() -> None:
                """Fail the worker if the lock connection silently died."""
                interval = min(max(settings.worker_poll_seconds * 10, 30), 300)
                while True:
                    await asyncio.sleep(interval)
                    if connection.closed:
                        raise RuntimeError("advisory lock connection is closed")
                    await connection.scalar(text("SELECT 1"))

            try:
                # A dead lock connection would let another replica take over the
                # same queue; restarting re-acquires the lock on a fresh connection.
                async with asyncio.TaskGroup() as group:
                    group.create_task(self.worker.run())
                    group.create_task(monitor_lock())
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


async def _supervise_loop(name: str, factory) -> None:
    """Keep one background loop alive without letting a sibling take it down."""
    failures = 0
    while True:
        try:
            await factory()
            failures = 0
            metrics.worker_recovered(name)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            failures += 1
            metrics.worker_restarted(name)
            if failures >= SupervisedWorker.failed_after_restarts:
                metrics.worker_failed(name)
            logger.exception("Background loop %s crashed; restarting", name)
            delay = min(max(settings.worker_poll_seconds * 2 ** min(failures - 1, 8), 5), 300)
            await asyncio.sleep(delay)


async def _recover_jobs_and_process(bot_client):
    async with db.Session.begin() as session:
        # Resume preparation immediately. Once the job tried an external
        # effect or received a delivery receipt, park it for reconciliation.
        processing = (await session.scalars(
            select(Job).where(Job.status == "processing").with_for_update()
        )).all()
        for job in processing:
            if any(job.payload.get(key) for key in ("effect_started", "delivered_at", "delivered_message_id")):
                job.status = "uncertain"
                job.retry_at = None
                reason = ("worker_restarted_after_delivery" if job.payload.get("delivered_at")
                          or job.payload.get("delivered_message_id") else "worker_restarted_during_delivery")
                job.payload = {
                    **terminal_job_payload(job.payload),
                    "delivery_error": reason,
                }
                if job.payload.get("kind") == "create_chat" and (work_id := job.payload.get("work_request_id")):
                    work = await session.get(WorkRequest, UUID(work_id), with_for_update=True)
                    if work is not None and work.status == "pending":
                        work.status, work.error = "uncertain", reason
            else:
                job.status = "pending"
                job.retry_at = None
    await process_jobs(bot_client)


async def recover_jobs_and_work(bot_client):
    async with asyncio.TaskGroup() as workers:
        # Each loop is supervised independently: an unhandled failure restarts
        # only that loop instead of cancelling the whole worker process.
        workers.create_task(_supervise_loop("jobs", lambda: _recover_jobs_and_process(bot_client)))
        workers.create_task(_supervise_loop(
            "portal", lambda: assignments.poll_portal_runs(db.Session, bot_client),
        ))
        workers.create_task(_supervise_loop(
            "chat_reconcile", lambda: reconcile_bot_chats_periodically(db.Session),
        ))
        workers.create_task(_supervise_loop(
            "agent", lambda: agents.run_agent_worker(db.Session, bot_client),
        ))
        workers.create_task(_supervise_loop(
            "retention", lambda: cleanup_inbound_events_periodically(db.Session),
        ))


async def job_worker(bot_client):
    """Backward-compatible entry point for the singleton job worker."""
    await SingleInstanceJobWorker(bot_client).run()


async def supervise_worker(bot_client):
    """Backward-compatible entry point used by tests and older integrations."""
    await JobWorker(bot_client).run()
