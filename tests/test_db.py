"""Lazy database engine and session-factory proxies."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

from gateway import db


def test_engine_options_depend_on_the_database_backend(monkeypatch):
    monkeypatch.setattr(db.settings, "database_url", "sqlite+aiosqlite:///tmp/test.db")
    assert db._engine_options() == {"pool_pre_ping": True}

    monkeypatch.setattr(db.settings, "database_url", "postgresql+asyncpg://db/test")
    options = db._engine_options()
    assert options["pool_pre_ping"] is True
    assert options["pool_size"] == db.settings.db_pool_size
    assert options["max_overflow"] == db.settings.db_max_overflow


def test_session_proxy_resolves_on_first_use(monkeypatch):
    calls = {}

    class Factory:
        def __call__(self, *args, **kwargs):
            calls["session"] = (args, kwargs)
            return "session"

        def begin(self, *args, **kwargs):
            calls["begin"] = (args, kwargs)
            return "transaction"

    monkeypatch.setattr(db, "get_session_factory", lambda: Factory())
    assert db.Session("arg", flag=True) == "session"
    assert calls["session"] == (("arg",), {"flag": True})
    assert db.Session.begin(readonly=True) == "transaction"
    assert calls["begin"] == ((), {"readonly": True})


async def test_engine_proxy_and_dispose(monkeypatch):
    engine = SimpleNamespace(dispose=AsyncMock(), echo="off")
    monkeypatch.setattr(db, "get_engine", lambda: engine)
    assert db.engine.echo == "off"

    monkeypatch.setattr(db, "_engine", engine)
    monkeypatch.setattr(db, "_session_factory", object())
    await db.dispose_engine()
    engine.dispose.assert_awaited_once()
    assert db._engine is None and db._session_factory is None

    # Disposing a never-opened engine is a no-op.
    await db.dispose_engine()
    engine.dispose.assert_awaited_once()
