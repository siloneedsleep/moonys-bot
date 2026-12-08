from __future__ import annotations

import re

import discord

DISCORD_MENTION_TAG_RE = re.compile(r"<@(?P<prefix>!|&)?(?P<id>\d+)>")


def resolve_guild_mentions(guild: discord.Guild | None, text: str) -> str:
    if guild is None or "@" not in text:
        return text
    lower_text = text.lower()
    entries: dict[str, str] = {}
    for member in getattr(guild, "members", ()) or ():
        mention = f"<@{member.id}>"
        for raw_name in (
            getattr(member, "name", None),
            getattr(member, "global_name", None),
            getattr(member, "display_name", None),
        ):
            if not raw_name:
                continue
            key = str(raw_name).strip().lower()
            if key and key not in ("everyone", "here") and f"@{key}" in lower_text:
                entries.setdefault(key, mention)
    for role in getattr(guild, "roles", ()) or ():
        if getattr(role, "is_default", lambda: False)():
            continue
        raw_role_name = getattr(role, "name", None)
        if not raw_role_name:
            continue
        key = str(raw_role_name).strip().lower()
        if key and key not in ("everyone", "here") and f"@{key}" in lower_text:
            entries.setdefault(key, f"<@&{role.id}>")
    if not entries:
        return text

    parts: list[str] = []
    for key in sorted(entries, key=len, reverse=True):
        escaped = re.escape(key)
        tail = r"(?!\w)" if key[-1].isalnum() else r"(?=$|\s|[,!?;:.)\]}\"'<])"
        parts.append(f"(?:{escaped}{tail})")
    pattern = re.compile(rf"(?<![\w<])@({'|'.join(parts)})", re.IGNORECASE)
    return pattern.sub(lambda match: entries[match.group(1).lower()], text)


def extract_discord_mentions(text: str) -> list[str]:
    if not text or "<@" not in text:
        return []
    seen: set[tuple[str, str]] = set()
    extracted: list[str] = []
    for match in DISCORD_MENTION_TAG_RE.finditer(text):
        prefix = match.group("prefix") or ""
        snowflake = match.group("id")
        kind = "role" if prefix == "&" else "user"
        dedup_key = (kind, snowflake)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        extracted.append(match.group(0))
    return extracted
