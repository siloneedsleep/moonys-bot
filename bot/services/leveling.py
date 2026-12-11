from __future__ import annotations

import math

import discord

from bot.database.models import LevelingConfig, UserLevelData

DANGEROUS = ("administrator", "manage_guild", "manage_roles", "manage_channels", "ban_members",
             "kick_members", "manage_webhooks", "mention_everyone", "moderate_members",
             "manage_messages", "manage_threads", "manage_events", "manage_nicknames",
             "move_members", "mute_members", "deafen_members", "view_audit_log",
             "manage_emojis_and_stickers", "manage_guild_expressions")


def xp_needed_for_level(level: int) -> int:
    level = max(0, level)
    return 5 * level * level + 50 * level + 100


def xp_for_next_level(level: int) -> int:
    return xp_needed_for_level(level)


def total_for_level(level: int) -> int:
    level = max(0, level)
    return 5 * level * (level - 1) * (2 * level - 1) // 6 + 25 * level * (level - 1) + 100 * level


def level_for_xp(xp: int) -> int:
    xp = max(0, xp)
    low, high = 0, 1
    while total_for_level(high) <= xp:
        high *= 2
    while low + 1 < high:
        mid = (low + high) // 2
        if total_for_level(mid) <= xp:
            low = mid
        else:
            high = mid
    return low


def calculate_level_progress(total_xp: int) -> tuple[int, int, int]:
    total_xp = max(0, total_xp)
    level = level_for_xp(total_xp)
    return level, total_xp - total_for_level(level), xp_for_next_level(level)


def rank_progress_bar(current: int, needed: int, width: int = 16) -> str:
    width = max(1, width)
    ratio = min(1.0, max(0.0, current / max(1, needed)))
    filled = min(width - 1, int(ratio * width))
    return "▰" * filled + "◈" + "▱" * (width - filled - 1)


def gain_xp(user: UserLevelData, amount: int) -> tuple[int, int]:
    if user.infinite_exp:
        return user.level, user.level
    before = level_for_xp(user.xp)
    user.xp = max(0, user.xp + max(0, amount))
    user.level = level_for_xp(user.xp)
    return before, user.level


def multiplier(config: LevelingConfig, member: discord.Member) -> float:
    values = [config.xp_multiplier_roles.get(role.id, 1.0) for role in member.roles]
    if getattr(member, "premium_since", None) is not None:
        values.append(config.booster_xp_multiplier)
    return max([1.0, *(value for value in values if math.isfinite(value) and 1 <= value <= 10)])


def safe_reward_role(role: discord.Role, guild: discord.Guild) -> bool:
    return bool(guild.me and role.guild.id == guild.id and not role.is_default() and not role.managed
                and role.tags is None and role < guild.me.top_role
                and not any(getattr(role.permissions, permission, False) for permission in DANGEROUS))


def eligible_voice_members(channel: discord.VoiceChannel, guild: discord.Guild, config: LevelingConfig) -> list[discord.Member]:
    if guild.afk_channel and channel.id == guild.afk_channel.id:
        return []
    if channel.id in config.ignored_channel_ids:
        return []
    if sum(1 for member in channel.members if not member.bot) < 2:
        return []
    eligible = [member for member in channel.members if not member.bot and member.voice
                and not (member.voice.self_mute or member.voice.self_deaf or member.voice.mute or member.voice.deaf)
                and not any(role.id in config.ignored_role_ids for role in member.roles)]
    return eligible
