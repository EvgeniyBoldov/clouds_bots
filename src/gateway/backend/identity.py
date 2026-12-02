"""Display identity of a message sender: the name, time zone and mention BotX provides.

BotX has no separate first and last name: callbacks carry the directory name in
``username`` and ``GET /api/v3/botx/users/by_huid`` returns it as ``name``. The whole
string is handed to the model, which tells a given name from a surname.
"""
from __future__ import annotations

import re
from datetime import datetime
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pybotx import MentionBuilder

MAX_NAME_CHARS = 200
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
# A complete tag first; leftover open/close tags are removed afterwards.
_EMBED_MENTION = re.compile(r"<embed_mention>.*?</embed_mention>|</?embed_mention>", re.DOTALL)


def display_name(value: object) -> str | None:
    """A cleaned directory name; markup goes so a name can never carry a mention tag."""
    if not isinstance(value, str):
        return None
    name = " ".join(_EMBED_MENTION.sub("", value).replace("<", " ").replace(">", " ").split())
    return name[:MAX_NAME_CHARS] or None


def safe_timezone(value: object, default: str | None = None) -> str | None:
    """The IANA zone name when BotX sent a usable one, else the default."""
    if isinstance(value, str) and value.strip():
        try:
            ZoneInfo(value.strip())
        except (ZoneInfoNotFoundError, ValueError):
            pass
        else:
            return value.strip()
    return default


def mention_tag(huid: object, name: str | None) -> str | None:
    """pybotx's inline mention; ``send_message``/``reply_message`` expand it into a BotX mention."""
    try:
        entity = UUID(str(huid))
    except (ValueError, TypeError):
        return None
    return str(MentionBuilder.user(entity_id=entity, name=display_name(name)))


def strip_foreign_mentions(text: str | None, allowed: str | None = None) -> str | None:
    """Keep only the gateway's own mention: pybotx would expand any other tag into a real one."""
    if text is None:
        return None
    if allowed:
        return allowed.join(_EMBED_MENTION.sub("", part) for part in text.split(allowed))
    return _EMBED_MENTION.sub("", text)


def local_time_facts(now: datetime, timezone: str | None) -> dict[str, str]:
    """Wall-clock facts for the model: calendar date, time, weekday and the zone they are in."""
    zone = safe_timezone(timezone, "UTC") or "UTC"
    local = now.astimezone(ZoneInfo(zone))
    offset = local.strftime("%z")
    return {
        "date": local.strftime("%Y-%m-%d"), "time": local.strftime("%H:%M"),
        "weekday": WEEKDAYS[local.weekday()], "utc_offset": f"{offset[:3]}:{offset[3:]}",
        "timezone": zone,
    }
