from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from bot.utils.discord_io import Problem
from bot.utils.time_parser import parse_duration

LOCAL = timezone(timedelta(hours=7))
MAX_DELAY = 30 * 86400
CLOCK = re.compile(r"(\d{1,2}):(\d{2})")


def parse_note_time(raw: str, now: float) -> float:
    text = raw.strip()
    if len(text) > 100:
        raise Problem.from_key("note.invalid_time")
    match = CLOCK.fullmatch(text)
    if match:
        hour, minute = map(int, match.groups())
        if hour > 23 or minute > 59:
            raise Problem.from_key("note.invalid_time")
        local = datetime.fromtimestamp(now, LOCAL)
        target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target.timestamp() <= now:
            target += timedelta(days=1)
        if target.timestamp() - now < 10:
            raise Problem.from_key("note.invalid_time")
        return target.timestamp()
    try:
        seconds = parse_duration(
            text,
            min_seconds=10,
            max_seconds=MAX_DELAY,
            range_error_key="note.invalid_time",
        )
    except (Problem, ValueError, OverflowError) as exc:
        raise Problem.from_key("note.invalid_time") from exc
    return now + seconds
