"""User resolution through BotX and grant serialisation."""
import uuid

from fastapi import HTTPException

from ..backend import botx_client
from ..backend.models import Bot, UserGrant


def grant_response(grant: UserGrant) -> dict:
    return {
        "id": grant.id,
        "internal_bot_id": str(grant.internal_bot_id),
        "bot_id": str(grant.internal_bot_id),
        "identity_type": grant.identity_type,
        "identity": grant.identity_value or grant.user_id,
        "ad_domain": grant.ad_domain,
        "display_name": grant.display_name,
        "email": grant.email,
        "user_huid": grant.user_id,
        "permission": grant.permission,
        "created_at": grant.created_at,
    }


async def resolve_botx_user_by_email(bot_record: Bot, email: str) -> dict | None:
    async with botx_client.BotXClient(
        bot_id=bot_record.id, cts_url=bot_record.cts_url, secret_key=bot_record.secret_key
    ) as client:
        return await client.find_user_by_email(email)


async def resolve_botx_user_by_ad(bot_record: Bot, ad_login: str, ad_domain: str) -> dict | None:
    async with botx_client.BotXClient(
        bot_id=bot_record.id, cts_url=bot_record.cts_url, secret_key=bot_record.secret_key
    ) as client:
        return await client.find_user_by_ad(ad_login, ad_domain)


async def resolve_botx_user_by_huid(bot: Bot | None, huid: uuid.UUID) -> dict | None:
    if not bot or not bot.enabled or not bot.cts_url or not bot.secret_key:
        return None
    try:
        async with botx_client.BotXClient(
            bot_id=bot.id, cts_url=bot.cts_url, secret_key=bot.secret_key, timeout=5.0
        ) as client:
            return await client.find_user_by_huid(huid)
    except (botx_client.BotXClientError, TimeoutError):
        return None


def botx_user_huid(record: dict) -> uuid.UUID:
    try:
        return uuid.UUID(str(record["user_huid"]))
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(502, "eXpress returned a malformed user record") from exc
