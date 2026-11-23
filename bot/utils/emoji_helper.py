from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

import discord

_TOKEN_RE = re.compile(
    r"```[\s\S]*?```|``[^`\n]+``|`[^`\n]*`"
    r"|<a?:[A-Za-z0-9_]{2,32}:\d+>"
    r"|<t:\d+(?::[tTdDfFR])?>"
    r"|https?://\S+"
    r"|:([A-Za-z0-9_]{2,32}):"
)
_CUSTOM_EMOJI_FULL_RE = re.compile(r"^<a?:[A-Za-z0-9_]{2,32}:\d+>$")
_SHORTCODE_ONLY_RE = re.compile(r"^:([A-Za-z0-9_]{2,32}):$")
_BARE_NAME_RE = re.compile(r"^[A-Za-z0-9_]{2,32}$")


def _format_emoji(emoji: Any) -> str:
    rendered = str(emoji)
    if _CUSTOM_EMOJI_FULL_RE.fullmatch(rendered):
        return rendered
    name = getattr(emoji, "name", None)
    emoji_id = getattr(emoji, "id", None)
    if (
        isinstance(name, str)
        and isinstance(emoji_id, int)
        and not isinstance(emoji_id, bool)
    ):
        prefix = "a" if getattr(emoji, "animated", False) else ""
        return f"<{prefix}:{name}:{emoji_id}>"
    return rendered


def _emojis_of(source: Any) -> Iterable[Any]:
    if source is None:
        return ()
    emojis = getattr(source, "emojis", None)
    if emojis is None:
        return ()
    return emojis


def _index_emojis(emojis: Iterable[Any]) -> tuple[dict[str, str], dict[str, str]]:
    exact: dict[str, str] = {}
    ci: dict[str, str] = {}
    for emoji in emojis:
        if not bool(getattr(emoji, "available", True)):
            continue
        name = getattr(emoji, "name", None)
        if not isinstance(name, str) or not name:
            continue
        formatted = _format_emoji(emoji)
        exact.setdefault(name, formatted)
        ci.setdefault(name.casefold(), formatted)
    return exact, ci


def _find_emoji_in(name: str, emojis: Iterable[Any]) -> str | None:
    folded = name.casefold()
    ci_match: str | None = None
    for emoji in emojis:
        if not bool(getattr(emoji, "available", True)):
            continue
        ename = getattr(emoji, "name", None)
        if not isinstance(ename, str) or not ename:
            continue
        if ename == name:
            return _format_emoji(emoji)
        if ci_match is None and ename.casefold() == folded:
            ci_match = _format_emoji(emoji)
    return ci_match


def resolve_emoji_shortcodes(
    text: str,
    guild: discord.Guild | None,
    *,
    bot: discord.Client | None = None,
) -> str:
    if not text or ":" not in text or (guild is None and bot is None):
        return text

    guild_maps: tuple[dict[str, str], dict[str, str]] | None = None
    bot_maps: tuple[dict[str, str], dict[str, str]] | None = None

    def _replace(match: re.Match[str]) -> str:
        nonlocal guild_maps, bot_maps
        name = match.group(1)
        if name is None:
            return match.group(0)

        if guild is not None:
            if guild_maps is None:
                guild_maps = _index_emojis(_emojis_of(guild))
            guild_exact, guild_ci = guild_maps
            hit = guild_exact.get(name) or guild_ci.get(name.casefold())
            if hit is not None:
                return hit

        if bot is not None:
            if bot_maps is None:
                bot_maps = _index_emojis(_emojis_of(bot))
            bot_exact, bot_ci = bot_maps
            hit = bot_exact.get(name) or bot_ci.get(name.casefold())
            if hit is not None:
                return hit

        return match.group(0)

    return _TOKEN_RE.sub(_replace, text)


def resolve_single_emoji(
    raw: str | None,
    guild: discord.Guild | None,
    *,
    bot: discord.Client | None = None,
) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if _CUSTOM_EMOJI_FULL_RE.fullmatch(cleaned):
        return cleaned

    shortcode_match = _SHORTCODE_ONLY_RE.fullmatch(cleaned)
    if shortcode_match is not None:
        name = shortcode_match.group(1)
    elif _BARE_NAME_RE.fullmatch(cleaned):
        name = cleaned
    else:
        return cleaned

    if guild is not None:
        hit = _find_emoji_in(name, _emojis_of(guild))
        if hit is not None:
            return hit
    if bot is not None:
        hit = _find_emoji_in(name, _emojis_of(bot))
        if hit is not None:
            return hit
    return cleaned
