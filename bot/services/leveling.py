from __future__ import annotations

import math

import discord

from bot.database.models import LevelingConfig, UserLevelData

DANGEROUS = ("administrator", "manage_guild", "manage_roles", "manage_channels", "ban_members",
             "kick_members", "manage_webhooks", "mention_everyone", "moderate_members")


def xp_needed_for_level(level: int) -> int:
    level = max(0, level)
    return 5 * level * level + 50 * level + 100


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


def gain_xp(user: UserLevelData, amount: int) -> tuple[int, int]:
    before = level_for_xp(user.xp)
    user.xp = max(0, user.xp + max(0, amount))
    user.level = level_for_xp(user.xp)
    return before, user.level


def multiplier(config: LevelingConfig, member: discord.Member) -> float:
    values = [config.xp_multiplier_roles.get(role.id, 1.0) for role in member.roles]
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
    eligible = [member for member in channel.members if not member.bot and member.voice
                and not (member.voice.self_mute or member.voice.self_deaf or member.voice.mute or member.voice.deaf)
                and not any(role.id in config.ignored_role_ids for role in member.roles)]
    return eligible if len(eligible) >= 2 else []
