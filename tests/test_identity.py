"""Sender identity helpers: directory names, wall-clock facts and BotX mentions."""

from datetime import UTC, datetime
from uuid import uuid4

from pybotx.models.message.mentions import find_and_replace_embed_mentions

from gateway.backend.identity import (
    display_name,
    local_time_facts,
    mention_tag,
    safe_timezone,
    strip_foreign_mentions,
)

OWN = "<embed_mention>USER:11111111-1111-1111-1111-111111111111:Иван</embed_mention>"
FOREIGN = "<embed_mention>USER:22222222-2222-2222-2222-222222222222:Чужой</embed_mention>"


def test_display_name_cleans_markup_and_caps_length():
    assert display_name(None) is display_name("") is display_name(42) is None
    assert display_name("  Иванов\n  Иван ") == "Иванов Иван"
    # A directory name can never smuggle a mention tag through to pybotx.
    assert display_name(f"{FOREIGN} Иванов Иван") == "Иванов Иван"
    assert display_name("<b>Иванов</b> Иван") == "b Иванов /b Иван"
    assert len(display_name("x" * 500)) == 200


def test_safe_timezone_accepts_iana_names_only():
    assert safe_timezone(" Europe/Moscow ") == "Europe/Moscow"
    assert safe_timezone("Mars/Olympus", "UTC") == "UTC"
    assert safe_timezone(None, "Europe/Moscow") == "Europe/Moscow"
    assert safe_timezone("../etc/passwd", None) is None


def test_local_time_facts_describe_the_wall_clock():
    # 2026-11-30 is a Monday; Novosibirsk is UTC+7 all year.
    facts = local_time_facts(datetime(2026, 11, 30, 10, 15, tzinfo=UTC), "Asia/Novosibirsk")
    assert facts == {
        "date": "2026-11-30", "time": "17:15", "weekday": "понедельник",
        "utc_offset": "+07:00", "timezone": "Asia/Novosibirsk",
    }
    # A zone that is already past midnight reports the next day and weekday.
    late = local_time_facts(datetime(2026, 11, 30, 22, 5, tzinfo=UTC), "Europe/Moscow")
    assert late["date"] == "2026-12-01" and late["time"] == "01:05" and late["weekday"] == "вторник"
    assert late["utc_offset"] == "+03:00"
    # Without a usable zone the facts are plain UTC.
    assert local_time_facts(datetime(2026, 11, 30, 22, 5, tzinfo=UTC), None)["timezone"] == "UTC"


def test_mention_tag_follows_the_pybotx_embed_format():
    huid = uuid4()
    assert mention_tag(huid, "Иванов Иван") == f"<embed_mention>USER:{huid}:Иванов Иван</embed_mention>"
    assert mention_tag(str(huid), None) == f"<embed_mention>USER:{huid}:</embed_mention>"
    assert mention_tag("not-a-uuid", "Иван") is None
    # pybotx expands the tag into a real mention with the directory name.
    body, mentions = find_and_replace_embed_mentions(f"Привет, {mention_tag(huid, 'Иванов Иван')}!")
    assert body.startswith("Привет, @{mention:") and len(mentions) == 1
    assert mentions[0].mention_data.user_huid == huid and mentions[0].mention_data.name == "Иванов Иван"


def test_strip_foreign_mentions_keeps_only_the_gateway_tag():
    text = f"{OWN} Привет! {FOREIGN} {OWN} <embed_mention>незакрытый"
    assert strip_foreign_mentions(text, OWN) == f"{OWN} Привет!  {OWN} незакрытый"
    assert strip_foreign_mentions(f"Привет {FOREIGN}") == "Привет "
    assert strip_foreign_mentions("Без тегов", OWN) == "Без тегов"
    assert strip_foreign_mentions(None, OWN) is None
