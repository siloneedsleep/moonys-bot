from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bot.main import Moonys

SUPPORTED_LANGUAGES: tuple[str, ...] = ("vi", "en")
DEFAULT_LANGUAGE = "vi"
LOCALES_DIR = Path(__file__).resolve().parent.parent / "locales"


def normalize_lang(lang: str | None) -> str:
    if not lang:
        return DEFAULT_LANGUAGE
    code = lang.strip().lower()
    return code if code in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def next_lang(lang: str | None) -> str:
    return "en" if normalize_lang(lang) == "vi" else "vi"


@lru_cache(maxsize=8)
def load_locale(lang: str) -> dict[str, str]:
    path = LOCALES_DIR / f"{lang}.json"
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    return {str(k): str(v) for k, v in data.items()}


def t(lang: str | None = DEFAULT_LANGUAGE, key: str = "", **kwargs: Any) -> str:
    code = normalize_lang(lang)
    template = load_locale(code).get(key)
    if template is None and code != DEFAULT_LANGUAGE:
        template = load_locale(DEFAULT_LANGUAGE).get(key)
    if template is None and code != "en":
        template = load_locale("en").get(key)
    if template is None:
        return key
    return template.format(**kwargs) if kwargs else template


async def guild_lang(bot: Moonys | None, guild_id: int | None) -> str:
    if bot is not None and guild_id and hasattr(bot, "db"):
        config = await bot.db.config(guild_id)
        return normalize_lang(config.language)
    return DEFAULT_LANGUAGE
