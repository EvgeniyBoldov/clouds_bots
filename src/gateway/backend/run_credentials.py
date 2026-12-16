"""Run-scoped credentials and the initiator identity lookup."""
from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from . import botx_client, credential_trace
from .a2a import A2AClient
from .a2a_run_token import (
    CHAT_RUN_CREDENTIALS_KEY,
    MAX_TASK_CREDENTIALS,
    RunCredentialError,
    build_task_credentials,
    normalize_entry,
    parse_stored_entry,
    stored_entry_payload,
)
from .agent_common import _uuid, logger
from .models import AgentTask, Bot, Chat
from .work_requests import credentials_for_submission


async def resolve_identity_mail(session_factory, task: AgentTask) -> str | None:
    """Resolve the initiator's mail from CTS and verify the returned HUID."""
    identity = task.initiator_identity or {}
    login, domain = identity.get("ad_login"), identity.get("ad_domain")
    huid = _uuid(task.initiator_huid)
    if huid is None:
        logger.info("A2A initiator mail lookup skipped task_id=%r reason=invalid_huid", task.task_id)
        return None
    async with session_factory() as session:
        bot = await session.get(Bot, task.bot_id)
    if bot is None or not bot.cts_url or not bot.secret_key:
        logger.info(
            "A2A initiator mail lookup skipped task_id=%r bot_id=%s reason=cts_not_configured "
            "bot_found=%s cts_url_present=%s bot_secret_present=%s",
            task.task_id, task.bot_id, bot is not None, bool(bot and bot.cts_url), bool(bot and bot.secret_key),
        )
        return None
    async with botx_client.BotXClient(
        bot_id=bot.id, cts_url=bot.cts_url, secret_key=bot.secret_key, timeout=5.0,
    ) as client:
        lookups = []
        if login and domain:
            lookups.append(("ad", client.find_user_by_ad, (login, domain)))
        lookups.append(("huid", client.find_user_by_huid, (huid,)))
        for method, lookup, args in lookups:
            try:
                record = await lookup(*args)
            except botx_client.BotXClientError as exc:
                logger.warning("A2A initiator mail lookup failed task_id=%r method=%s error=%s",
                               task.task_id, method, type(exc).__name__)
                continue
            huid_match = bool(record and _uuid(record.get("user_huid")) == huid)
            email = record.get("email") if huid_match else None
            email = email.strip() if isinstance(email, str) else ""
            usable = "@" in email and len(email) <= 320
            logger.info("A2A initiator mail lookup task_id=%r method=%s record_found=%s huid_match=%s mail_usable=%s",
                        task.task_id, method, bool(record), huid_match, usable)
            if usable:
                return email
    return None


def chat_run_credential_entries(settings: dict) -> list[dict] | None:
    """Run-credential entries from the chat meta; None when the chat carries none."""
    stored = settings.get(CHAT_RUN_CREDENTIALS_KEY)
    if stored is None:
        return None
    if not isinstance(stored, list):
        raise RunCredentialError("Chat run credentials must be a list")
    return [parse_stored_entry(entry) for entry in stored]


async def set_chat_run_credential(
    session, *, bot_id: UUID, chat_id: UUID, source_slug: str, auth_type: str, payload: dict,
) -> None:
    """Store one run credential as chat meta, encrypted at rest.

    An entry with the same ``source_slug`` is replaced, so an external system can
    refresh a chat's temporary token at any time; the next submission (including
    a retry of an already queued task) picks the refreshed value up.
    """
    try:
        entry = normalize_entry({"source_slug": source_slug, "auth_type": auth_type, "payload": payload})
    except RunCredentialError as exc:
        raise HTTPException(422, str(exc)) from exc
    chat = await session.scalar(select(Chat).where(
        Chat.bot_id == bot_id, Chat.chat_id == chat_id,
    ).with_for_update())
    if chat is None:
        raise HTTPException(404, "Чат не найден.")
    settings = dict(chat.settings or {})
    stored = settings.get(CHAT_RUN_CREDENTIALS_KEY)
    try:
        if stored is None:
            entries: list[dict] = []
        elif isinstance(stored, list):
            entries = [parse_stored_entry(item) for item in stored]
        else:
            raise RunCredentialError("Chat run credentials must be a list")
    except RunCredentialError as exc:
        raise HTTPException(422, str(exc)) from exc
    entries = [item for item in entries if item["source_slug"] != entry["source_slug"]]
    entries.append(entry)
    if len(entries) > MAX_TASK_CREDENTIALS:
        raise HTTPException(422, f"Чат допускает не более {MAX_TASK_CREDENTIALS} креденшелов.")
    settings[CHAT_RUN_CREDENTIALS_KEY] = [
        {
            "source_slug": item["source_slug"],
            "auth_type": item["auth_type"],
            "payload": stored_entry_payload(item["payload"]),
        }
        for item in entries
    ]
    chat.settings = settings


async def _run_credentials_for_task(
    session_factory, task: AgentTask, client: A2AClient,
) -> list[dict[str, str]] | None:
    """Build credentials for this submission attempt using the task's stored scope."""
    trace_ids = {
        "task_id": task.task_id, "chat_id": task.chat_id,
        "work_request_id": task.work_request_id, "a2a_integration_id": client.system.id,
    }
    if task.work_request_id is not None:
        entries = await credentials_for_submission(session_factory, task, client.system.id, client.url)
        if (
            client.system.auth_type != "bearer" or not client.system.token
            or not client.url.startswith("https://") or not client.system.effective_verify_tls
        ):
            raise RunCredentialError("Work credentials require a verified HTTPS Bearer A2A connection.")
    else:
        entries = None
        if task.bot_id is not None:
            async with session_factory() as session:
                chat = await session.scalar(select(Chat).where(
                    Chat.bot_id == task.bot_id, Chat.chat_id == task.chat_id,
                ))
            if chat is not None:
                entries = chat_run_credential_entries(chat.settings or {})
    if credential_trace.enabled():
        credential_trace.trace(
            "gateway_a2a_credentials_loaded", **trace_ids,
            storage="work_request" if task.work_request_id is not None else "chat",
            credentials=[
                credential_trace.credential_fields(entry["source_slug"], entry["auth_type"], entry["payload"])
                for entry in map(normalize_entry, entries or [])
            ],
        )
    if entries is None:
        return None
    integration_token = client.system.token
    if client.system.auth_type != "bearer" or not integration_token:
        # The blob key is the token the portal sees in Authorization: Bearer.
        raise RunCredentialError("Run credentials require a Bearer token on the A2A connection.")
    return build_task_credentials(
        integration_token=integration_token, task_id=task.task_id, entries=entries,
    )
