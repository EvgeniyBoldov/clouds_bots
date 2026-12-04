"""Database engine and session factory shared by every gateway component.

Keeping them in a tiny dependency-free module lets backend services and routers
import the session factory without importing the application (and without the
old ``gateway.main`` circular imports). Tests may replace ``Session`` here.

The engine and session factory are created lazily on first use, so importing the
ASGI entry point (or a script that only re-exports names) does not open a pool.
``engine`` and ``Session`` remain module attributes with the usual API.
"""
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from .backend.config import settings

_engine = None
_session_factory = None


def _engine_options() -> dict:
    options: dict = {"pool_pre_ping": True}
    if not settings.database_url.startswith("sqlite"):
        # SQLite (tests) does not support the QueuePool tuning options.
        options.update(
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=settings.db_pool_timeout,
            pool_recycle=settings.db_pool_recycle,
        )
    return options


def get_engine():
    global _engine
    if _engine is None:
        _engine = create_async_engine(settings.database_url, **_engine_options())
    return _engine


def get_session_factory():
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(get_engine(), expire_on_commit=False)
    return _session_factory


class _SessionFactoryProxy:
    """Callable/minimal ``async_sessionmaker`` surface resolved on first use."""

    def __call__(self, *args, **kwargs):
        return get_session_factory()(*args, **kwargs)

    def begin(self, *args, **kwargs):
        return get_session_factory().begin(*args, **kwargs)


class _EngineProxy:
    """Forward the ``AsyncEngine`` API to the lazily created engine."""

    def __getattr__(self, name):
        return getattr(get_engine(), name)


Session = _SessionFactoryProxy()
engine = _EngineProxy()


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None
