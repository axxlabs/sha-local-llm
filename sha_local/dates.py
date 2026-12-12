# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Copyright (C) 2026 Axxlabs Limited
"""Dates and times, in one place (SPEC §3.5.12, §3.4).

- The household's time zone (`tz`, `now`).
- What tools take, and cards show for editing: `YYYY-MM-DD HH:MM`, or `YYYY-MM-DD` for a whole day (`parse_local`,
  `when_of`, `editable`).
- What tools give the model: DD/MM/YYYY (`say`, `for_model`). The model writes dates in its own words, working
  out other days from the date and weekday of each message's date line (2026-11-29: the date system that kept weekdays
  from it is gone). A card says the day in words (`in_words`), worked out here, for the person to check.
"""

from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo

INPUT = "%Y-%m-%d %H:%M"


def tz(config_or_name) -> ZoneInfo:
    """The household's time zone: from a name, a config, or anything with a config (a tool's context)."""
    if isinstance(config_or_name, str):
        return ZoneInfo(config_or_name)
    config = getattr(config_or_name, "config", config_or_name)
    return ZoneInfo(config.timezone)


def now(config_or_name) -> dt.datetime:
    return dt.datetime.now(tz(config_or_name))


def parse_local(text: str, zone: ZoneInfo) -> dt.datetime | None:
    """'2026-11-22 09:00' (or with a T, or an offset) → an aware local datetime."""
    try:
        when = dt.datetime.fromisoformat(str(text).strip().replace("/", "-"))
    except ValueError:
        return None
    return when.replace(tzinfo=zone) if when.tzinfo is None else when.astimezone(zone)


def when_of(value, zone: ZoneInfo) -> dt.datetime | dt.date | None:
    """'2026-11-24 19:00' → a local time; '2026-11-24' → a whole day."""
    text = str(value or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return dt.date.fromisoformat(text)
        except ValueError:
            return None
    return parse_local(text, zone)


def editable(value: dt.datetime | dt.date) -> str:
    """As tools take it and cards show it, so a card's value reads back the same way."""
    return value.strftime(INPUT) if isinstance(value, dt.datetime) else value.isoformat()


def for_model(when: dt.datetime) -> str:
    """A time for the model: DD/MM/YYYY HH:MM."""
    return when.strftime("%d/%m/%Y %H:%M")


def in_words(day: str) -> str:
    """'2026-12-02…' → 'Wednesday 02 December 2026', for a card, so the person sees at once if it's the wrong day;
    "?" when it isn't a date."""
    try:
        return dt.date.fromisoformat(day.strip()[:10]).strftime("%A %d %B %Y")
    except ValueError:
        return "?"


def say(d: dt.date) -> str:
    """A full date, DD/MM/YYYY, for the model."""
    return d.strftime("%d/%m/%Y")
