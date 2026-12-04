"""The one-off credential backfill is idempotent and keeps ORM reads working."""
import uuid

from cryptography.fernet import Fernet
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from gateway.backend.config import settings
from gateway.backend.models import Base, Bot
from gateway.encrypt_credentials import encrypt_existing


@compiles(JSONB, "sqlite")
def sqlite_jsonb(_type, _compiler, **_kw):
    return "JSON"


async def test_encrypt_existing_encrypts_legacy_rows_once(monkeypatch, tmp_path):
    monkeypatch.setattr(
        settings, "database_url", f"sqlite+aiosqlite:///{tmp_path / 'credentials.db'}"
    )
    monkeypatch.setattr(settings, "secret_encryption_key", "")

    engine = create_async_engine(settings.database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add(Bot(
                id=uuid.uuid4(),
                name="legacy-bot",
                cts_url="https://cts.test",
                secret_key="legacy-secret",
            ))

        monkeypatch.setattr(
            settings, "secret_encryption_key", Fernet.generate_key().decode("ascii")
        )
        assert await encrypt_existing() == 1
        assert await encrypt_existing() == 0

        async with sessions() as session:
            at_rest = (await session.execute(text("SELECT secret_key FROM bots"))).scalar()
            assert at_rest is not None and at_rest.startswith("fernet:")
            bot = (await session.scalars(select(Bot))).one()
            assert bot.secret_key == "legacy-secret"
    finally:
        await engine.dispose()
