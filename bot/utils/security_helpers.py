from __future__ import annotations

import asyncio
from collections.abc import Hashable
from typing import Any
from weakref import WeakValueDictionary

import discord

from bot.database.models import GuildConfig
from bot.utils.discord_io import Problem, api

DANGEROUS_PERMISSIONS: tuple[str, ...] = (
    "administrator",
    "manage_guild",
    "manage_channels",
    "manage_roles",
    "manage_webhooks",
    "ban_members",
    "kick_members",
    "manage_messages",
    "manage_threads",
    "moderate_members",
    "manage_events",
)
DEFAULT_BOT_OWNER_ID = 914831312295165982


def system_bot_ids(bot: Any, guild: discord.Guild | None = None) -> set[int]:
    ids: set[int] = set()
    if guild is not None and guild.me is not None:
        ids.add(guild.me.id)
    bot_user = getattr(bot, "user", None)
    if bot_user is not None and isinstance(getattr(bot_user, "id", None), int):
        ids.add(bot_user.id)
    app_id = getattr(bot, "application_id", None)
    if isinstance(app_id, int) and app_id > 0:
        ids.add(app_id)
    return ids


def trusted_owner_ids(bot: Any, guild: discord.Guild | None = None) -> set[int]:
    ids: set[int] = {DEFAULT_BOT_OWNER_ID}
    if guild is not None:
        guild_owner_id = getattr(guild, "owner_id", None)
        if isinstance(guild_owner_id, int) and guild_owner_id > 0:
            ids.add(guild_owner_id)
    if bot is None:
        return ids
    settings = getattr(bot, "settings", None)
    settings_owner_id = getattr(settings, "owner_id", None)
    if isinstance(settings_owner_id, int) and settings_owner_id > 0:
        ids.add(settings_owner_id)
    bot_owner_id = getattr(bot, "owner_id", None)
    if isinstance(bot_owner_id, int) and bot_owner_id > 0:
        ids.add(bot_owner_id)
    for extra_id in getattr(bot, "owner_ids", None) or ():
        if isinstance(extra_id, int) and extra_id > 0:
            ids.add(extra_id)
    application = getattr(bot, "application", None)
    if application is not None:
        app_owner_id = getattr(getattr(application, "owner", None), "id", None)
        if isinstance(app_owner_id, int) and app_owner_id > 0:
            ids.add(app_owner_id)
        team = getattr(application, "team", None)
        for member in getattr(team, "members", None) or ():
            member_id = getattr(member, "id", None)
            if isinstance(member_id, int) and member_id > 0:
                ids.add(member_id)
    return ids


def is_trusted_system_actor(
    bot: Any,
    guild: discord.Guild | None,
    target: discord.abc.Snowflake | int | None,
    config: GuildConfig | None = None,
) -> bool:
    if target is None:
        return False
    uid = target if isinstance(target, int) else getattr(target, "id", None)
    if not isinstance(uid, int):
        return False
    if uid in system_bot_ids(bot, guild) or uid in trusted_owner_ids(bot, guild):
        return True
    if config is not None:
        if uid in config.whitelisted_user_ids or uid in config.trusted_bot_ids:
            return True
        member = (
            target
            if not isinstance(target, int) and hasattr(target, "roles")
            else (guild.get_member(uid) if guild is not None else None)
        )
        roles = getattr(member, "roles", ()) or ()
        if any(getattr(r, "id", None) in config.trusted_roles for r in roles):
            return True
    return False


class Locks:
    def __init__(self) -> None:
        self._locks: WeakValueDictionary[Hashable, asyncio.Lock] = WeakValueDictionary()

    def for_key(self, key: Hashable) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock


def check_target(member: discord.Member, actor: discord.Member | None = None) -> None:
    guild = member.guild
    if (
        guild.me is None
        or member.id in (guild.owner_id, guild.me.id)
        or member.top_role >= guild.me.top_role
    ):
        raise Problem.from_key("security.outside_hierarchy")
    if actor and (
        member == actor
        or (actor.id != guild.owner_id and member.top_role >= actor.top_role)
    ):
        raise Problem.from_key("security.below_your_role")


def assignable(member: discord.Member) -> list[discord.Role]:
    return [r for r in member.roles if r.is_assignable()]


async def replace_roles(
    member: discord.Member, roles: list[discord.Role], reason: str
) -> None:
    kept = [r for r in member.roles if not r.is_default() and not r.is_assignable()]
    await api(
        "Cập nhật vai trò thành viên",
        member.edit(roles=list(set(kept + roles)), reason=reason[:512]),
    )


LOCK_FLAGS = (
    "send_messages",
    "send_messages_in_threads",
    "add_reactions",
    "connect",
    "create_instant_invite",
)


def stripped(permissions: discord.Permissions) -> discord.Permissions:
    result = discord.Permissions(permissions.value)
    result.update(**dict.fromkeys(LOCK_FLAGS, False))
    return result


async def members(guild: discord.Guild) -> list[discord.Member]:
    if not guild.chunked:
        return await api("Tải danh sách thành viên server", guild.chunk(cache=True))
    return list(guild.members)


async def resolve_member(guild: discord.Guild, key: int | None) -> discord.Member:
    if key is None:
        raise Problem.from_key("security.member_unidentified")
    member = guild.get_member(key)
    if member is not None:
        return member
    return await api("Tải thông tin thành viên", guild.fetch_member(key))
