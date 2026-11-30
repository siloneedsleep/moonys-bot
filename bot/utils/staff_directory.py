from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

import discord

TIERS = ("owner", "board", "developer", "admin", "staff")
WORDS = {
    "board": (
        "ban quan tri",
        "hoi dong quan tri",
        "hdqt",
        "bqt",
        "co owner",
        "founder",
        "dong sang lap",
        "chu tich",
        "giam doc",
        "management",
        "board",
        "board of directors",
        "council",
    ),
    "developer": (
        "developer",
        "dev",
        "ky thuat",
        "lap trinh",
        "tech lead",
        "coder",
        "tech",
    ),
    "admin": (
        "admin",
        "adm",
        "administrator",
        "quan tri vien",
        "quan tri",
        "qtv",
        "head admin",
        "head mod",
        "head staff",
        "manager",
        "quan ly",
    ),
    "staff": (
        "nhan vien",
        "staff",
        "mod",
        "moderator",
        "kiem duyet",
        "helper",
        "supporter",
        "support",
        "ho tro",
        "event",
        "tu van",
        "tmod",
        "trial mod",
        "trial",
        "thu viec",
    ),
}
PERMISSIONS = {
    "admin": ("administrator", "manage_guild", "manage_roles"),
    "staff": (
        "ban_members",
        "kick_members",
        "moderate_members",
        "manage_channels",
        "manage_messages",
        "manage_nicknames",
        "manage_threads",
        "mute_members",
        "move_members",
    ),
}


def normalize_role_name(name: str) -> str:
    text = unicodedata.normalize("NFKD", name.casefold().replace("đ", "d"))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return " ".join(re.sub(r"[^\w]+", " ", text, flags=re.UNICODE).replace("_", " ").split())


def role_tier(role: discord.Role) -> str | None:
    if role.is_default() or role.managed or role.tags is not None:
        return None
    name = normalize_role_name(role.name)
    if not name or re.search(r"(?:^| )staff team(?: |$)", name):
        return None
    padded = f" {name} "
    for tier in TIERS[1:]:
        if any(f" {word} " in padded for word in WORDS[tier]) or any(
            getattr(role.permissions, permission, False) for permission in PERMISSIONS.get(tier, ())
        ):
            return tier
    return None


@dataclass(frozen=True, slots=True)
class StaffEntry:
    member: discord.Member
    role: discord.Role | None = None
    bot_owner: bool = False
    server_owner: bool = False


def staff_directory(guild: discord.Guild, bot_owner_ids: set[int]) -> dict[str, list[StaffEntry]]:
    tiers: dict[str, list[StaffEntry]] = {tier: [] for tier in TIERS}
    for member in guild.members:
        if member.bot:
            continue
        bot_owner, server_owner = member.id in bot_owner_ids, member.id == guild.owner_id
        if bot_owner or server_owner:
            tiers["owner"].append(StaffEntry(member, bot_owner=bot_owner, server_owner=server_owner))
            continue
        matching: dict[str, list[discord.Role]] = {tier: [] for tier in TIERS[1:]}
        for role in member.roles:
            tier = role_tier(role)
            if tier:
                matching[tier].append(role)
        for tier in TIERS[1:]:
            if matching[tier]:
                role = max(matching[tier], key=lambda item: (item.position, item.id))
                tiers[tier].append(StaffEntry(member, role))
                break
        else:
            gperms = getattr(member, "guild_permissions", None)
            if gperms is not None:
                if getattr(gperms, "administrator", False):
                    tiers["admin"].append(StaffEntry(member, None))
                elif any(
                    getattr(gperms, perm, False)
                    for perm in (
                        "manage_guild",
                        "manage_channels",
                        "manage_roles",
                        "ban_members",
                        "kick_members",
                        "moderate_members",
                        "manage_messages",
                    )
                ):
                    tiers["staff"].append(StaffEntry(member, None))
    for tier, entries in tiers.items():
        entries.sort(key=lambda entry: (-(entry.role.position if entry.role else 0), entry.member.display_name.casefold(), entry.member.id))
    return tiers
