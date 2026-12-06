"""Transit crypto for A2A run-scoped credentials (CONTRACT.md, the Clouds side).

A transient credential of an external data source travels inside the A2A task
body (field ``credentials``) only as ciphertext: Clouds derives the encryption
key from its own integration token — the same secret sent in the
``Authorization`` header — so the portal can decrypt the blob exactly once, at
the admission boundary, and nobody else can. The construction must stay
identical to the portal's ``a2a_run_token_crypto`` reference:

- key:    HKDF-SHA256(ikm=integration_token, salt, info) -> 32 bytes (AES-256)
- cipher: AES-256-GCM, 96-bit random nonce, 128-bit tag
- AAD:    "a2a-run-token-v1|{task_id}" binds the ciphertext to one task, so a
          stolen blob cannot be replayed into another task. Cross-integration
          binding comes from the key: only the integration token holder can
          derive it. The raw token is never used as an AES key.
- blob:   base64( version byte | nonce | ciphertext+tag )

While a credential waits in the chat meta between submissions it is encrypted
at rest by :mod:`gateway.backend.secrets` (Fernet); this module then re-encrypts
it for one task on every submission attempt. No secret material is logged or
persisted in plaintext by this module.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .secrets import decrypt as decrypt_at_rest
from .secrets import encrypt as encrypt_at_rest

CHAT_RUN_CREDENTIALS_KEY = "a2a_run_credentials"

_VERSION = b"\x01"
_SALT = b"ml-portal-a2a-run-credential"
_INFO = b"a2a-run-credential-v1"
_KEY_LEN = 32  # AES-256
_NONCE_LEN = 12
_TAG_LEN = 16

# CONTRACT.md: the ``credentials`` field values, checked before submission.
AUTH_TYPES = frozenset({"token", "bearer", "basic", "api_key"})
MAX_TASK_CREDENTIALS = 16
MAX_SOURCE_SLUG = 255
MAX_AUTH_TYPE = 50
MAX_BLOB_CHARS = 4096  # the portal's TaskCredential.token length limit


class RunCredentialError(ValueError):
    """Invalid run-credential data; messages never contain secret material."""


def encrypt_run_credential(*, integration_token: str, task_id: str, payload: dict[str, Any]) -> str:
    """Encrypt one credential payload for one task of one integration.

    Returns the base64 blob of the CONTRACT.md task body field ``credentials``.
    """
    _require_token_and_task(integration_token, task_id)
    if not isinstance(payload, dict):
        raise RunCredentialError("Run credential payload must be a JSON object")
    key = _derive_key(integration_token)
    nonce = os.urandom(_NONCE_LEN)
    # json.dumps without arguments matches the portal's reference implementation.
    plaintext = json.dumps(payload).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, _aad(task_id))
    return base64.b64encode(_VERSION + nonce + ciphertext).decode("ascii")


def decrypt_run_credential(*, integration_token: str, task_id: str, blob: str) -> dict[str, Any]:
    """Decrypt a run-credential blob for this task.

    A wrong key, a tampered blob or an AAD (task) mismatch all raise
    :class:`RunCredentialError`; the failure reason intentionally stays generic.
    Used by tests and diagnostics — the gateway itself only encrypts.
    """
    _require_token_and_task(integration_token, task_id)
    if not isinstance(blob, str):
        raise RunCredentialError("Run credential blob must be a string")
    try:
        raw = base64.b64decode(blob.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
        raise RunCredentialError("Run credential blob is not valid base64") from exc
    if len(raw) < 1 + _NONCE_LEN + _TAG_LEN or not raw.startswith(_VERSION):
        raise RunCredentialError("Run credential blob is malformed or has an unsupported version")
    nonce = raw[1:1 + _NONCE_LEN]
    ciphertext = raw[1 + _NONCE_LEN:]
    key = _derive_key(integration_token)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, _aad(task_id))
        payload = json.loads(plaintext.decode("utf-8"))
    except Exception as exc:  # wrong key, tampering, wrong task: indistinguishable
        raise RunCredentialError("Run credential decryption failed") from exc
    if not isinstance(payload, dict):
        raise RunCredentialError("Run credential payload must be a JSON object")
    return payload


def build_task_credentials(
    *, integration_token: str, task_id: str, entries: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Validate stored entries and produce the CONTRACT.md ``credentials`` field.

    Each entry is ``{"source_slug": str, "auth_type": str, "payload": dict}``;
    the payload is validated against the auth type exactly like the portal's
    admission boundary validates it, so a built field cannot be 422-ed there.
    """
    _require_token_and_task(integration_token, task_id)
    if not isinstance(entries, list) or not entries:
        raise RunCredentialError("Run credentials must be a non-empty list")
    if len(entries) > MAX_TASK_CREDENTIALS:
        raise RunCredentialError(f"Run credentials accept at most {MAX_TASK_CREDENTIALS} entries")
    field: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in entries:
        entry = normalize_entry(raw)
        if entry["source_slug"] in seen:
            raise RunCredentialError(f"Duplicate run credential source {entry['source_slug']!r}")
        seen.add(entry["source_slug"])
        blob = encrypt_run_credential(
            integration_token=integration_token, task_id=task_id, payload=entry["payload"],
        )
        if len(blob) > MAX_BLOB_CHARS:
            raise RunCredentialError(f"Run credential for {entry['source_slug']!r} exceeds the blob size limit")
        field.append({
            "source_slug": entry["source_slug"], "auth_type": entry["auth_type"], "token": blob,
        })
    return field


def normalize_entry(raw: object) -> dict[str, Any]:
    """Validate and normalize one credential entry to the builder input shape.

    Accepts ``{"source_slug": str, "auth_type": str, "payload": dict}`` and
    returns the cleaned copy; raises :class:`RunCredentialError` otherwise.
    """
    if not isinstance(raw, dict):
        raise RunCredentialError("Run credential entry must be an object")
    source_slug = _clean_source_slug(raw.get("source_slug"))
    auth_type = _clean_auth_type(raw.get("auth_type"))
    payload = raw.get("payload")
    validate_payload(auth_type, payload)
    return {"source_slug": source_slug, "auth_type": auth_type, "payload": payload}


def validate_payload(auth_type: str, payload: object) -> None:
    """Check the plaintext payload shape for the auth type, mirroring the portal."""
    if not isinstance(payload, dict):
        raise RunCredentialError(f"Run credential payload for {auth_type!r} must be a JSON object")
    if auth_type == "token":
        _require_secret(payload, "token")
    elif auth_type == "bearer":
        if not any(_secret_value(payload.get(key)) for key in ("token", "access_token")):
            raise RunCredentialError("Bearer run credential requires 'token' or 'access_token'")
    elif auth_type == "basic":
        _require_secret(payload, "username")
        _require_secret(payload, "password")
    elif auth_type == "api_key":
        _require_secret(payload, "api_key")
    else:  # pragma: no cover - auth_type is validated before this point
        raise RunCredentialError(f"Unknown run credential auth type {auth_type!r}")


def parse_stored_entry(raw: object) -> dict[str, Any]:
    """Read one chat-meta entry into the ``build_task_credentials`` input shape.

    The stored form is ``{"source_slug": str, "auth_type": str, "payload": str}``
    where ``payload`` is a Fernet-encrypted JSON object (or legacy plaintext
    JSON). Raises :class:`RunCredentialError` on any structural damage.
    """
    if not isinstance(raw, dict):
        raise RunCredentialError("Chat run credential entry must be an object")
    source_slug = _clean_source_slug(raw.get("source_slug"))
    auth_type = _clean_auth_type(raw.get("auth_type"))
    encrypted = raw.get("payload")
    if not isinstance(encrypted, str) or not encrypted.strip():
        raise RunCredentialError(f"Run credential {source_slug!r} has no stored payload")
    try:
        payload = json.loads(decrypt_at_rest(encrypted))
    except (json.JSONDecodeError, TypeError) as exc:
        raise RunCredentialError(
            f"Run credential {source_slug!r} payload is not JSON; check GATEWAY_SECRET_ENCRYPTION_KEY"
        ) from exc
    except Exception as exc:  # secrets.decrypt: wrong or missing GATEWAY_SECRET_ENCRYPTION_KEY
        raise RunCredentialError(
            f"Run credential {source_slug!r} cannot be decrypted; check GATEWAY_SECRET_ENCRYPTION_KEY"
        ) from exc
    if not isinstance(payload, dict):
        raise RunCredentialError(f"Run credential {source_slug!r} payload must be a JSON object")
    return normalize_entry({"source_slug": source_slug, "auth_type": auth_type, "payload": payload})


def stored_entry_payload(payload: dict[str, Any]) -> str:
    """Serialize and encrypt one payload for storage in the chat meta."""
    return encrypt_at_rest(json.dumps(payload))


def _derive_key(integration_token: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=_KEY_LEN,
        salt=_SALT,
        info=_INFO,
    ).derive(integration_token.encode("utf-8"))


def _aad(task_id: str) -> bytes:
    return f"a2a-run-token-v1|{task_id}".encode()


def _require_token_and_task(integration_token: str, task_id: str) -> None:
    if not integration_token or not task_id:
        raise RunCredentialError("Run credential requires the integration token and task id")


def _clean_source_slug(value: object) -> str:
    if not isinstance(value, str):
        raise RunCredentialError("Run credential source_slug must be a string")
    source_slug = value.strip()
    if not source_slug or len(source_slug) > MAX_SOURCE_SLUG:
        raise RunCredentialError(f"Run credential source_slug must be 1..{MAX_SOURCE_SLUG} symbols")
    return source_slug


def _clean_auth_type(value: object) -> str:
    if not isinstance(value, str):
        raise RunCredentialError("Run credential auth_type must be a string")
    auth_type = value.strip()
    if auth_type not in AUTH_TYPES:
        raise RunCredentialError(
            f"Run credential auth_type must be one of {sorted(AUTH_TYPES)}, got {auth_type!r}"
        )
    if len(auth_type) > MAX_AUTH_TYPE:  # pragma: no cover - AUTH_TYPES entries are far shorter
        raise RunCredentialError(f"Run credential auth_type must be at most {MAX_AUTH_TYPE} symbols")
    return auth_type


def _require_secret(payload: dict[str, Any], key: str) -> None:
    if not _secret_value(payload.get(key)):
        raise RunCredentialError(f"Run credential payload requires a non-empty string {key!r}")


def _secret_value(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None
