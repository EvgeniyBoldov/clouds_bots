"""Encrypt plaintext credential columns in place.

Run once after setting ``GATEWAY_SECRET_ENCRYPTION_KEY`` on an installation
that already contains credentials. The script is safe to re-run: rows that
already carry the ``fernet:`` marker are skipped.
"""
import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from gateway.backend.config import settings
from gateway.backend.models import AgentLLM, Bot, ExternalA2AAgent, NotificationIntegration
from gateway.backend.secrets import PREFIX, encrypt

TARGETS = (
    (Bot, "secret_key"),
    (NotificationIntegration, "outbound_token"),
    (ExternalA2AAgent, "token"),
    (AgentLLM, "api_key"),
)


async def encrypt_existing() -> int:
    if not settings.secret_encryption_key:
        raise SystemExit("Set GATEWAY_SECRET_ENCRYPTION_KEY before running this script")

    engine = create_async_engine(settings.database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    changed = 0
    try:
        async with sessions() as session:
            for model, column in TARGETS:
                # Raw SQL reads the stored bytes, bypassing the decrypting type,
                # so legacy plaintext can be distinguished from ciphertext.
                rows = await session.execute(text(
                    f"SELECT id, {column} FROM {model.__tablename__} WHERE {column} IS NOT NULL"
                ))
                for row_id, value in rows:
                    if value and not value.startswith(PREFIX):
                        await session.execute(
                            text(
                                f"UPDATE {model.__tablename__} "
                                f"SET {column} = :value WHERE id = :id"
                            ),
                            {"value": encrypt(value), "id": row_id},
                        )
                        changed += 1
            await session.commit()
    finally:
        await engine.dispose()
    return changed


async def main() -> None:
    changed = await encrypt_existing()
    print(f"Encrypted {changed} credential value(s).")


if __name__ == "__main__":
    asyncio.run(main())
