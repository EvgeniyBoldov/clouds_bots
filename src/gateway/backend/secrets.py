"""Application-level encryption for credentials stored in the database.

Values are encrypted transparently by :class:`EncryptedText`. Legacy plaintext
rows keep working: anything without the ``fernet:`` marker is returned as-is
and re-encrypted the next time it is written. Set
``GATEWAY_SECRET_ENCRYPTION_KEY`` to a Fernet key to enable encryption.
"""
from __future__ import annotations

from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Text
from sqlalchemy.types import TypeDecorator

from .config import settings

PREFIX = "fernet:"


@lru_cache(maxsize=8)
def _fernet(key: str) -> Fernet:
    return Fernet(key.encode("ascii"))


def _key() -> str:
    return settings.secret_encryption_key


def encrypt(value: str | None) -> str | None:
    key = _key()
    if value is None or not key or value.startswith(PREFIX):
        return value
    return PREFIX + _fernet(key).encrypt(value.encode("utf-8")).decode("ascii")


def decrypt(value: str | None) -> str | None:
    if value is None or not value.startswith(PREFIX):
        return value
    key = _key()
    if not key:
        raise RuntimeError(
            "Encrypted credential found but GATEWAY_SECRET_ENCRYPTION_KEY is not set"
        )
    try:
        return _fernet(key).decrypt(value[len(PREFIX):].encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError(
            "Cannot decrypt credential: GATEWAY_SECRET_ENCRYPTION_KEY is wrong"
        ) from exc


class EncryptedText(TypeDecorator):
    """TEXT column that encrypts on write and decrypts on read."""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return encrypt(value)

    def process_result_value(self, value, dialect):
        return decrypt(value)
