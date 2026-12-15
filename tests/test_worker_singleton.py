"""The advisory-lock wrapper around the job worker."""
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import worker


class FakeConnection:
    def __init__(self, *, lock_attempts=1, unlock_error=None):
        self.lock_attempts = lock_attempts
        self.unlock_error = unlock_error
        self.closed = False
        self.executed = []
        self.lock_calls = 0
        self.queries = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def scalar(self, statement):
        sql = str(statement)
        self.queries.append(sql)
        if "pg_try_advisory_lock" in sql:
            self.lock_calls += 1
            return self.lock_calls >= self.lock_attempts
        return 1

    async def execute(self, statement):
        self.executed.append(str(statement))
        if self.unlock_error is not None:
            raise self.unlock_error


def engine_with(dialect: str, connection=None):
    return SimpleNamespace(
        dialect=SimpleNamespace(name=dialect),
        connect=lambda: connection,
    )


def singleton(monkeypatch, engine, connection):
    monkeypatch.setattr(worker.db, "engine", engine)
    instance = worker.SingleInstanceJobWorker(bot_client=object())
    run = AsyncMock()
    instance.worker = SimpleNamespace(run=run)
    return instance, run


async def test_singleton_runs_directly_outside_postgres(monkeypatch):
    instance, run = singleton(
        monkeypatch, engine_with("sqlite", FakeConnection()), FakeConnection(),
    )
    await instance.work()
    run.assert_awaited_once()


async def test_singleton_waits_for_the_lock_then_releases_it(monkeypatch):
    connection = FakeConnection(lock_attempts=3)
    instance, run = singleton(
        monkeypatch, engine_with("postgresql", connection), connection,
    )
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(
        TaskGroup=asyncio.TaskGroup, sleep=sleep,
    ))

    # The worker finishes immediately; the lock monitor then sees a dead
    # connection and tears the group down with a RuntimeError.
    async def run_once():
        connection.closed = True

    run.side_effect = run_once
    with pytest.raises(ExceptionGroup) as failure:
        await instance.work()
    assert any(isinstance(error, RuntimeError) for error in failure.value.exceptions)
    assert connection.lock_calls == 3
    assert len(sleeps) >= 3
    assert any("pg_advisory_unlock" in sql for sql in connection.executed)


async def test_singleton_keeps_monitoring_a_live_lock(monkeypatch):
    connection = FakeConnection()
    instance, run = singleton(
        monkeypatch, engine_with("postgresql", connection), connection,
    )
    calls = []

    async def sleep(seconds):
        calls.append(seconds)
        # Let the monitor poll once and then report the connection as closed.
        if len(calls) >= 3:
            connection.closed = True

    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(
        TaskGroup=asyncio.TaskGroup, sleep=sleep,
    ))
    run.side_effect = asyncio.CancelledError

    with pytest.raises(BaseExceptionGroup):
        await instance.work()
    assert "SELECT 1" in connection.queries


async def test_singleton_warns_when_the_unlock_fails(monkeypatch, caplog):
    connection = FakeConnection(unlock_error=RuntimeError("gone"))
    instance, run = singleton(
        monkeypatch, engine_with("postgresql", connection), connection,
    )

    async def sleep(_seconds):
        connection.closed = True

    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(
        TaskGroup=asyncio.TaskGroup, sleep=sleep,
    ))
    run.side_effect = asyncio.CancelledError

    with caplog.at_level(logging.WARNING, logger="gateway"), pytest.raises(BaseExceptionGroup):
        await instance.work()
    assert "Could not release the worker advisory lock" in caplog.text
