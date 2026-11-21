from __future__ import annotations

import re

from bot.utils.discord_io import Problem
from bot.utils.i18n import DEFAULT_LANGUAGE, t

DURATION_TOKEN = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
DURATION_UNITS: dict[str, int] = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}
MIN_DURATION_SECONDS = 5
MAX_DURATION_SECONDS = 365 * 86400
MAX_TIMEOUT_SECONDS = 28 * 86400


def parse_duration(
    raw: str,
    *,
    min_seconds: int = MIN_DURATION_SECONDS,
    max_seconds: int = MAX_DURATION_SECONDS,
    range_error_key: str = "giveaway.err.duration_range",
) -> int:
    text = raw.strip().lower()
    if not text:
        raise Problem.from_key("giveaway.err.duration_empty")
    tokens = list(DURATION_TOKEN.finditer(text))
    if not tokens or "".join(m.group(0) for m in tokens).replace(
        " ", ""
    ) != text.replace(" ", ""):
        raise Problem.from_key("giveaway.err.duration_invalid")
    total = sum(int(m.group(1)) * DURATION_UNITS[m.group(2).lower()] for m in tokens)
    if not min_seconds <= total <= max_seconds:
        raise Problem.from_key(range_error_key)
    return total


def format_duration(seconds: int, lang: str = DEFAULT_LANGUAGE) -> str:
    remaining = max(0, int(seconds))
    parts: list[str] = []
    for unit_key, unit_seconds in (
        ("time.unit.day", 86400),
        ("time.unit.hour", 3600),
        ("time.unit.minute", 60),
        ("time.unit.second", 1),
    ):
        if remaining >= unit_seconds:
            count, remaining = divmod(remaining, unit_seconds)
            parts.append(f"{count} {t(lang, unit_key)}")
    return " ".join(parts) if parts else f"0 {t(lang, 'time.unit.second')}"
