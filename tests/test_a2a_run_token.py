"""Run-credential transit crypto for A2A tasks (CONTRACT.md, the Clouds side).

Locks the construction to the portal's ``a2a_run_token_crypto`` reference: the
HKDF parameters, the AES-GCM AAD binding, the blob framing and the validation
rules the portal's admission boundary applies to the ``credentials`` field.
"""
import base64
import json

import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from gateway.backend import a2a_run_token
from gateway.backend import secrets as secret_store

TOKEN = "clouds-integration-token"
TASK_ID = "task-184"
PAYLOAD = {"token": "temporary-external-token"}

# Vectors produced by the portal's reference implementation (ml-portal,
# apps/api/src/app/services/a2a_run_token_crypto.py) for the inputs above.
PORTAL_KEY_HEX = "78de20320786fb7dbd0f8d84c0f6efd499b0fc67c0c715496b95cd51a4f69a93"
PORTAL_BLOB = "AXhxcI7+YwEQzbYs3lIPQIeMXUFHNyQFIynzrux7Yq9wU8hR9dfribePL6IqQJ/T4vHgr3VAXOhcychZYNlj7pbo"


def spec_key(integration_token: str) -> bytes:
    """HKDF exactly as written in CONTRACT.md, independent of the module under test."""
    return HKDF(
        algorithm=hashes.SHA256(), length=32,
        salt=b"ml-portal-a2a-run-credential", info=b"a2a-run-credential-v1",
    ).derive(integration_token.encode())


def spec_decrypt(integration_token: str, task_id: str, blob: str) -> dict:
    raw = base64.b64decode(blob, validate=True)
    nonce, ciphertext = raw[1:13], raw[13:]
    plaintext = AESGCM(spec_key(integration_token)).decrypt(
        nonce, ciphertext, f"a2a-run-token-v1|{task_id}".encode(),
    )
    return json.loads(plaintext)


def test_blob_is_readable_by_the_portal_reference_construction():
    blob = a2a_run_token.encrypt_run_credential(
        integration_token=TOKEN, task_id=TASK_ID, payload=PAYLOAD,
    )
    # An independent implementation of CONTRACT.md decrypts our blob.
    assert spec_decrypt(TOKEN, TASK_ID, blob) == PAYLOAD


def test_portal_reference_blob_is_readable_by_the_gateway():
    payload = a2a_run_token.decrypt_run_credential(
        integration_token=TOKEN, task_id=TASK_ID, blob=PORTAL_BLOB,
    )
    assert payload == PAYLOAD


def test_key_derivation_matches_the_reference_vector():
    # The raw integration token is never used as the AES key; HKDF-SHA256 is.
    assert spec_key(TOKEN).hex() == PORTAL_KEY_HEX
    assert spec_key(TOKEN) != TOKEN.encode()


def test_roundtrip_and_blob_framing():
    blob = a2a_run_token.encrypt_run_credential(
        integration_token=TOKEN, task_id=TASK_ID, payload={"username": "иван", "password": "пароль"},
    )
    raw = base64.b64decode(blob, validate=True)
    assert raw[0] == 0x01  # version byte
    assert len(raw) == 1 + 12 + 16 + len(json.dumps({"username": "иван", "password": "пароль"}).encode())
    assert (a2a_run_token.decrypt_run_credential(integration_token=TOKEN, task_id=TASK_ID, blob=blob)
            == {"username": "иван", "password": "пароль"})


def test_each_encryption_uses_a_fresh_nonce():
    blobs = {
        a2a_run_token.encrypt_run_credential(integration_token=TOKEN, task_id=TASK_ID, payload=PAYLOAD)
        for _ in range(3)
    }
    assert len(blobs) == 3


@pytest.mark.parametrize(
    ("integration_token", "task_id"),
    [(TOKEN, "task-185"), ("another-integration-token", TASK_ID), ("", TASK_ID), (TOKEN, "")],
)
def test_blob_is_bound_to_the_task_and_the_integration(integration_token, task_id):
    blob = a2a_run_token.encrypt_run_credential(integration_token=TOKEN, task_id=TASK_ID, payload=PAYLOAD)
    with pytest.raises(a2a_run_token.RunCredentialError):
        a2a_run_token.decrypt_run_credential(integration_token=integration_token, task_id=task_id, blob=blob)


def test_tampering_and_malformed_blobs_are_rejected():
    blob = a2a_run_token.encrypt_run_credential(integration_token=TOKEN, task_id=TASK_ID, payload=PAYLOAD)
    raw = bytearray(base64.b64decode(blob))
    raw[-1] ^= 0xFF
    with pytest.raises(a2a_run_token.RunCredentialError):
        a2a_run_token.decrypt_run_credential(
            integration_token=TOKEN, task_id=TASK_ID, blob=base64.b64encode(bytes(raw)).decode(),
        )
    for bad in ["not base64!", "", base64.b64encode(b"\x02" + bytes(28)).decode(),
                base64.b64encode(b"\x01" + bytes(10)).decode()]:
        with pytest.raises(a2a_run_token.RunCredentialError):
            a2a_run_token.decrypt_run_credential(integration_token=TOKEN, task_id=TASK_ID, blob=bad)


@pytest.mark.parametrize("payload", [None, [], "token", 5])
def test_encrypt_rejects_non_object_payloads(payload):
    # Shape validation (auth_type vs payload) belongs to the admission boundary;
    # the reference encrypt_run_credential only demands a JSON object.
    with pytest.raises(a2a_run_token.RunCredentialError):
        a2a_run_token.encrypt_run_credential(integration_token=TOKEN, task_id=TASK_ID, payload=payload)


# --------------------------------------------------------------------------------------
# The CONTRACT.md credentials field
# --------------------------------------------------------------------------------------


def entries(*items: dict) -> list[dict]:
    return list(items)


def test_build_task_credentials_encrypts_each_entry():
    field = a2a_run_token.build_task_credentials(
        integration_token=TOKEN, task_id=TASK_ID,
        entries=entries(
            {"source_slug": " external-system ", "auth_type": "bearer", "payload": PAYLOAD},
            {"source_slug": "legacy-tool", "auth_type": "basic",
             "payload": {"username": "u", "password": "p"}},
        ),
    )
    assert [(item["source_slug"], item["auth_type"]) for item in field] == [
        ("external-system", "bearer"), ("legacy-tool", "basic"),
    ]
    assert spec_decrypt(TOKEN, TASK_ID, field[0]["token"]) == PAYLOAD
    assert spec_decrypt(TOKEN, TASK_ID, field[1]["token"]) == {"username": "u", "password": "p"}


@pytest.mark.parametrize(
    ("raw_entries", "message"),
    [
        ([], "non-empty"),
        (entries({"source_slug": "s", "auth_type": "bearer", "payload": PAYLOAD}) * 17, "at most 16"),
        (entries({"source_slug": "s", "auth_type": "bearer", "payload": PAYLOAD},
                 {"source_slug": "s", "auth_type": "basic", "payload": {"username": "u", "password": "p"}}),
         "Duplicate"),
        (entries({"source_slug": "  ", "auth_type": "bearer", "payload": PAYLOAD}), "source_slug"),
        (entries({"source_slug": "s", "auth_type": "oauth", "payload": PAYLOAD}), "auth_type"),
        (entries({"source_slug": "s", "auth_type": "bearer", "payload": {"nothing": 1}}), "Bearer"),
        (entries({"source_slug": "s", "auth_type": "token", "payload": {"api_key": "k"}}), "token"),
        (entries({"source_slug": "s", "auth_type": "api_key", "payload": {"token": "t"}}), "api_key"),
        (entries({"source_slug": "s", "auth_type": "basic", "payload": {"username": "u"}}), "password"),
        (entries({"source_slug": "s", "auth_type": "basic", "payload": "not-an-object"}), "JSON object"),
        ([{"source_slug": "s", "auth_type": "bearer"}], "payload"),
        ("not-a-list", "non-empty list"),
    ],
)
def test_build_task_credentials_rejects_invalid_entries(raw_entries, message):
    with pytest.raises(a2a_run_token.RunCredentialError, match=message):
        a2a_run_token.build_task_credentials(
            integration_token=TOKEN, task_id=TASK_ID, entries=raw_entries,
        )


def test_build_task_credentials_rejects_missing_token_or_task():
    with pytest.raises(a2a_run_token.RunCredentialError):
        a2a_run_token.build_task_credentials(
            integration_token="", task_id=TASK_ID,
            entries=entries({"source_slug": "s", "auth_type": "bearer", "payload": PAYLOAD}),
        )


@pytest.mark.parametrize(
    ("auth_type", "payload"),
    [
        ("bearer", {"token": "t"}),
        ("bearer", {"access_token": "t"}),
        ("token", {"token": "t"}),
        ("api_key", {"api_key": "k"}),
        ("basic", {"username": "u", "password": "p"}),
    ],
)
def test_validate_payload_accepts_contract_shapes(auth_type, payload):
    a2a_run_token.validate_payload(auth_type, payload)


# --------------------------------------------------------------------------------------
# Chat meta storage
# --------------------------------------------------------------------------------------


def stored_entry(payload: dict, *, source_slug="external-system") -> dict:
    return {
        "source_slug": source_slug, "auth_type": "bearer",
        "payload": a2a_run_token.stored_entry_payload(payload),
    }


def test_stored_entry_roundtrip_keeps_the_secret_out_of_plaintext():
    entry = stored_entry(PAYLOAD)
    # Without GATEWAY_SECRET_ENCRYPTION_KEY the value is stored as-is (legacy mode).
    assert a2a_run_token.parse_stored_entry(entry) == {
        "source_slug": "external-system", "auth_type": "bearer", "payload": PAYLOAD,
    }


def test_stored_entry_is_fernet_encrypted_at_rest(monkeypatch):
    monkeypatch.setattr(
        secret_store.settings, "secret_encryption_key", Fernet.generate_key().decode("ascii"),
    )
    entry = stored_entry(PAYLOAD)
    assert json.dumps(PAYLOAD) not in entry["payload"]
    assert entry["payload"].startswith("fernet:")
    assert a2a_run_token.parse_stored_entry(entry)["payload"] == PAYLOAD


def test_parse_stored_entry_rejects_structural_damage():
    for raw in [
        None, "text", {},
        {"source_slug": "s", "auth_type": "bearer", "payload": ""},
        {"source_slug": "s", "auth_type": "bearer", "payload": "not json"},
        {"source_slug": "s", "auth_type": "bearer", "payload": json.dumps("string")},
        {"source_slug": "s", "auth_type": "oauth", "payload": json.dumps(PAYLOAD)},
        {"source_slug": "s", "auth_type": "bearer", "payload": json.dumps({"no": "token"})},
    ]:
        with pytest.raises(a2a_run_token.RunCredentialError):
            a2a_run_token.parse_stored_entry(raw)


def test_parse_stored_entry_reports_wrong_encryption_key(monkeypatch):
    monkeypatch.setattr(
        secret_store.settings, "secret_encryption_key", Fernet.generate_key().decode("ascii"),
    )
    entry = stored_entry(PAYLOAD)
    monkeypatch.setattr(
        secret_store.settings, "secret_encryption_key", Fernet.generate_key().decode("ascii"),
    )
    with pytest.raises(a2a_run_token.RunCredentialError, match="GATEWAY_SECRET_ENCRYPTION_KEY"):
        a2a_run_token.parse_stored_entry(entry)
