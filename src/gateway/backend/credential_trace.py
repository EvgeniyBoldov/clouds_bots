"""Opt-in correlation for the run credential path across gateway and portal."""

import hashlib
import logging
import os

logger = logging.getLogger(__name__)


def enabled() -> bool:
    return os.getenv("RUN_CREDENTIAL_TRACE") == "1"


def fingerprint(value: object) -> str | None:
    if not enabled() or not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]


def credential_fields(source_slug: str, auth_type: str, payload: dict) -> dict:
    token = payload.get("token") or payload.get("access_token") or payload.get("api_key")
    header = payload.get("header")
    return {
        "source_slug": source_slug,
        "auth_type": auth_type,
        "header": header if isinstance(header, str) else None,
        "token_fp": fingerprint(token),
    }


def trace(stage: str, **fields: object) -> None:
    if enabled():
        logger.info("run_credential_trace stage=%s %s", stage, " ".join(
            f"{key}={value!r}" for key, value in fields.items()
        ))
