from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands, tasks
from pymongo import UpdateOne

from bot.config import ALLOWED_GUILD_ID
from bot.database.adapter import MongoRepository
from bot.utils.checks import MoonCog

if TYPE_CHECKING:
    from motor.motor_asyncio import AsyncIOMotorCollection, AsyncIOMotorDatabase

    from bot.main import Moonys

log = logging.getLogger(__name__)

LEGACY_OFFICIAL_GUILD_ID = 1516046884609720350
BULK_BATCH_SIZE = 500


def _avatar_128_url(target: discord.Member | discord.User) -> str:
    avatar = target.display_avatar
    with_size = getattr(avatar, "with_size", None)
    if callable(with_size):
        return str(with_size(128).url)
    return str(avatar.url)


def build_member_cache_doc(
    guild: discord.Guild,
    member: discord.Member,
    now: float | None = None,
) -> dict[str, Any]:
    stamp = float(time.time() if now is None else now)
    global_name = getattr(member, "global_name", None)
    return {
        "guild_id": int(guild.id),
        "user_id": int(member.id),
        "username": str(member.name),
        "global_name": str(global_name) if global_name else None,
        "display_name": str(member.display_name),
        "avatar_url": _avatar_128_url(member),
        "role_ids": [int(r.id) for r in member.roles],
        "is_guild_owner": bool(member.id == guild.owner_id),
        "is_bot": bool(member.bot),
        "updated_at": stamp,
    }


def build_role_cache_doc(
    guild: discord.Guild,
    role: discord.Role,
    now: float | None = None,
) -> dict[str, Any]:
    stamp = float(time.time() if now is None else now)
    color_val = int(role.color.value) if getattr(role, "color", None) is not None else 0
    return {
        "guild_id": int(guild.id),
        "role_id": int(role.id),
        "name": str(role.name),
        "color": color_val,
        "position": int(role.position),
        "updated_at": stamp,
    }


def _member_fingerprint(
    guild: discord.Guild, member: discord.Member
) -> tuple[str, str | None, str, str, tuple[int, ...], bool]:
    global_name = getattr(member, "global_name", None)
    return (
        str(member.name),
        str(global_name) if global_name else None,
        str(member.display_name),
        _avatar_128_url(member),
        tuple(int(r.id) for r in member.roles),
        bool(member.id == guild.owner_id),
    )


class WebSync(MoonCog):
    """Zero-disk-write MongoDB member & role metadata sync for Moonys Web Hub."""

    def __init__(self, bot: Moonys) -> None:
        super().__init__(bot)
        self._indexes_ready = False
        self._initial_synced = False
        self._sync_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        if isinstance(self.bot.db, MongoRepository) and not self.periodic_refresh.is_running():
            self.periodic_refresh.start()

    async def cog_unload(self) -> None:
        if self.periodic_refresh.is_running():
            self.periodic_refresh.cancel()

    def _mongo_db(self) -> AsyncIOMotorDatabase[Any] | None:
        repo = self.bot.db
        if not isinstance(repo, MongoRepository):
            return None
        db = getattr(repo, "database", None)
        if db is not None:
            return db  # type: ignore[no-any-return]
        return getattr(repo.collection, "database", None)

    def _collections(
        self,
    ) -> tuple[
        AsyncIOMotorCollection[dict[str, Any]],
        AsyncIOMotorCollection[dict[str, Any]],
    ] | None:
        db = self._mongo_db()
        if db is None:
            return None
        return db["discord_users_cache"], db["discord_roles_cache"]

    async def ensure_indexes(self) -> bool:
        if self._indexes_ready:
            return True
        cols = self._collections()
        if cols is None:
            return False
        users_col, roles_col = cols
        await asyncio.gather(
            users_col.create_index([("guild_id", 1), ("user_id", 1)], unique=True),
            users_col.create_index([("guild_id", 1), ("display_name", 1)]),
            users_col.create_index([("guild_id", 1), ("username", 1)]),
            roles_col.create_index([("guild_id", 1), ("role_id", 1)], unique=True),
        )
        self._indexes_ready = True
        return True

    async def sync_guild(self, guild: discord.Guild) -> tuple[int, int]:
        cols = self._collections()
        if cols is None:
            return (0, 0)
        await self.ensure_indexes()
        users_col, roles_col = cols
        now = time.time()
        gid = int(guild.id)

        member_ops: list[UpdateOne] = []
        for member in list(guild.members):
            doc = build_member_cache_doc(guild, member, now=now)
            member_ops.append(
                UpdateOne(
                    {"guild_id": gid, "user_id": int(member.id)},
                    {"$set": doc},
                    upsert=True,
                )
            )

        synced_members = 0
        for idx in range(0, len(member_ops), BULK_BATCH_SIZE):
            chunk = member_ops[idx : idx + BULK_BATCH_SIZE]
            if chunk:
                await users_col.bulk_write(chunk, ordered=False)
                synced_members += len(chunk)

        role_ops: list[UpdateOne] = []
        role_ids: list[int] = []
        for role in list(guild.roles):
            rid = int(role.id)
            role_ids.append(rid)
            rdoc = build_role_cache_doc(guild, role, now=now)
            role_ops.append(
                UpdateOne(
                    {"guild_id": gid, "role_id": rid},
                    {"$set": rdoc},
                    upsert=True,
                )
            )

        if role_ops:
            await roles_col.bulk_write(role_ops, ordered=False)
            await roles_col.delete_many(
                {"guild_id": gid, "role_id": {"$nin": role_ids}}
            )

        return (synced_members, len(role_ops))

    async def sync_all_guilds(self) -> int:
        if self._collections() is None:
            return 0
        async with self._sync_lock:
            guilds = list(self.bot.guilds)
            priority = {ALLOWED_GUILD_ID, LEGACY_OFFICIAL_GUILD_ID}
            guilds.sort(key=lambda g: (0 if g.id in priority else 1, g.id))
            total_members = 0
            for guild in guilds:
                try:
                    members_count, roles_count = await self.sync_guild(guild)
                    total_members += members_count
                    log.info(
                        "WebSync: synced %d members and %d roles for guild %s (%d)",
                        members_count,
                        roles_count,
                        guild.name,
                        guild.id,
                    )
                except Exception:
                    log.exception(
                        "WebSync: failed bulk sync for guild %s", getattr(guild, "id", "?")
                    )
            return total_members

    async def upsert_single_member(self, member: discord.Member) -> None:
        cols = self._collections()
        if cols is None:
            return
        try:
            await self.ensure_indexes()
            users_col, _ = cols
            doc = build_member_cache_doc(member.guild, member)
            await users_col.update_one(
                {"guild_id": int(member.guild.id), "user_id": int(member.id)},
                {"$set": doc},
                upsert=True,
            )
        except Exception:
            log.exception("WebSync: failed single member upsert for %s", member.id)

    @tasks.loop(minutes=30)
    async def periodic_refresh(self) -> None:
        if not self._initial_synced:
            return
        await self.sync_all_guilds()

    @periodic_refresh.before_loop
    async def _before_periodic_refresh(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._collections() is None or self._initial_synced:
            return
        self._initial_synced = True
        await self.sync_all_guilds()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        await self.upsert_single_member(member)

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if self._collections() is None:
            return
        if _member_fingerprint(after.guild, before) == _member_fingerprint(
            after.guild, after
        ):
            return
        await self.upsert_single_member(after)

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User) -> None:
        if self._collections() is None:
            return
        before_key = (
            before.name,
            getattr(before, "global_name", None),
            _avatar_128_url(before),
        )
        after_key = (
            after.name,
            getattr(after, "global_name", None),
            _avatar_128_url(after),
        )
        if before_key == after_key:
            return
        for guild in list(self.bot.guilds):
            member = guild.get_member(after.id)
            if member is not None:
                await self.upsert_single_member(member)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role) -> None:
        cols = self._collections()
        if cols is None:
            return
        try:
            await self.ensure_indexes()
            _, roles_col = cols
            doc = build_role_cache_doc(role.guild, role)
            await roles_col.update_one(
                {"guild_id": int(role.guild.id), "role_id": int(role.id)},
                {"$set": doc},
                upsert=True,
            )
        except Exception:
            log.exception("WebSync: failed role create sync for %s", role.id)

    @commands.Cog.listener()
    async def on_guild_role_update(
        self, before: discord.Role, after: discord.Role
    ) -> None:
        cols = self._collections()
        if cols is None:
            return
        if (
            before.name == after.name
            and before.color == after.color
            and before.position == after.position
        ):
            return
        try:
            await self.ensure_indexes()
            _, roles_col = cols
            doc = build_role_cache_doc(after.guild, after)
            await roles_col.update_one(
                {"guild_id": int(after.guild.id), "role_id": int(after.id)},
                {"$set": doc},
                upsert=True,
            )
        except Exception:
            log.exception("WebSync: failed role update sync for %s", after.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        cols = self._collections()
        if cols is None:
            return
        try:
            _, roles_col = cols
            await roles_col.delete_one(
                {"guild_id": int(role.guild.id), "role_id": int(role.id)}
            )
        except Exception:
            log.exception("WebSync: failed role delete sync for %s", role.id)


async def setup(bot: Moonys) -> None:
    await bot.add_cog(WebSync(bot))
