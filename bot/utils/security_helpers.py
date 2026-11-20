from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Hashable
from time import monotonic
from weakref import WeakValueDictionary

import discord

from bot.database.models import GuildConfig
from bot.utils.discord_io import Problem, api


class Locks:
    def __init__(self) -> None:
        self._locks: WeakValueDictionary[Hashable, asyncio.Lock] = WeakValueDictionary()

    def for_key(self, key: Hashable) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock


class Velocity:
    def __init__(self) -> None:
        self.events: dict[Hashable, deque[float]] = {}
        self.cleanup_at = 0.0

    def add(self, key: Hashable, seconds: int) -> int:
        now = monotonic()
        if now >= self.cleanup_at:
            self.events = {
                k: v for k, v in self.events.items() if v and v[-1] >= now - 3600
            }
            self.cleanup_at = now + 300
        events = self.events.setdefault(key, deque())
        while events and events[0] < now - seconds:
            events.popleft()
        events.append(now)
        return len(events)


def risk_factors(member: discord.Member, config: GuildConfig) -> list[str]:
    age = (discord.utils.utcnow() - member.created_at).days
    factors = []
    if age < config.age_days:
        factors.append(f"account age {age}d")
    if member.avatar is None:
        factors.append("no avatar")
    return factors


def check_target(member: discord.Member, actor: discord.Member | None = None) -> None:
    guild = member.guild
    if (
        member.id in (guild.owner_id, guild.me.id)
        or member.top_role >= guild.me.top_role
    ):
        raise Problem("That member is outside my role hierarchy.")
    if actor and (
        member == actor
        or (actor.id != guild.owner_id and member.top_role >= actor.top_role)
    ):
        raise Problem("Choose a member below your highest role.")


def assignable(member: discord.Member) -> list[discord.Role]:
    return [r for r in member.roles if r.is_assignable()]


async def replace_roles(
    member: discord.Member, roles: list[discord.Role], reason: str
) -> None:
    kept = [r for r in member.roles if r.managed and not r.is_default()]
    await api(
        "Update member roles",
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
        return await api("Fetch server members", guild.chunk(cache=True))
    return list(guild.members)


async def resolve_member(guild: discord.Guild, key: int | None) -> discord.Member:
    if key is None:
        raise Problem("Discord did not identify this member.")
    member = guild.get_member(key)
    if member is not None:
        return member
    return await api("Fetch server member", guild.fetch_member(key))
