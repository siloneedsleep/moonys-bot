from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from bot.cogs.web_sync import (
    WebSync,
    build_member_cache_doc,
    build_role_cache_doc,
)
from bot.database.adapter import MongoRepository


class FakeMotorCollection:
    def __init__(self) -> None:
        self.docs: dict[tuple[int, int], dict[str, Any]] = {}
        self.indexes: list[tuple[Any, bool]] = []
        self.bulk_calls = 0
        self.update_calls = 0

    async def create_index(self, keys: Any, unique: bool = False) -> str:
        self.indexes.append((list(keys), unique))
        return "idx"

    async def bulk_write(self, ops: list[Any], ordered: bool = False) -> None:
        self.bulk_calls += 1
        for op in ops:
            filt = op._filter
            doc = op._doc["$set"]
            key_field = "user_id" if "user_id" in filt else "role_id"
            self.docs[(int(filt["guild_id"]), int(filt[key_field]))] = dict(doc)

    async def update_one(
        self, filt: dict[str, Any], update: dict[str, Any], upsert: bool = False
    ) -> None:
        self.update_calls += 1
        key_field = "user_id" if "user_id" in filt else "role_id"
        key = (int(filt["guild_id"]), int(filt[key_field]))
        if upsert or key in self.docs:
            self.docs[key] = dict(update["$set"])

    async def delete_one(self, filt: dict[str, Any]) -> None:
        key_field = "user_id" if "user_id" in filt else "role_id"
        self.docs.pop((int(filt["guild_id"]), int(filt[key_field])), None)

    async def delete_many(self, filt: dict[str, Any]) -> None:
        gid = int(filt["guild_id"])
        keep = set(filt["role_id"]["$nin"])
        to_remove = [
            key for key in self.docs if key[0] == gid and key[1] not in keep
        ]
        for key in to_remove:
            self.docs.pop(key, None)


def _fake_avatar(url_base: str) -> Any:
    class _Av:
        url = f"{url_base}?size=1024"

        def with_size(self, size: int) -> Any:
            return SimpleNamespace(url=f"{url_base}?size={size}")

    return _Av()


def _fake_role(role_id: int, name: str, color: int, position: int, guild: Any = None) -> Any:
    return SimpleNamespace(
        id=role_id,
        name=name,
        color=SimpleNamespace(value=color),
        position=position,
        guild=guild,
    )


def _fake_member(
    guild: Any,
    user_id: int,
    username: str,
    display_name: str,
    global_name: str | None = None,
    roles: list[Any] | None = None,
    bot: bool = False,
    avatar_base: str = "https://cdn.discordapp.com/avatars/1/hash.png",
) -> Any:
    return SimpleNamespace(
        id=user_id,
        name=username,
        global_name=global_name,
        display_name=display_name,
        display_avatar=_fake_avatar(avatar_base),
        roles=roles or [],
        bot=bot,
        guild=guild,
    )


class WebSyncTests(unittest.IsolatedAsyncioTestCase):
    def _build_mongo_bot(self, guilds: list[Any]) -> tuple[Any, FakeMotorCollection, FakeMotorCollection]:
        users_col = FakeMotorCollection()
        roles_col = FakeMotorCollection()
        records_col = SimpleNamespace(
            database={
                "discord_users_cache": users_col,
                "discord_roles_cache": roles_col,
            }
        )
        repo = MongoRepository.__new__(MongoRepository)
        repo.collection = records_col  # type: ignore[assignment]
        repo.client = MagicMock()
        bot = SimpleNamespace(
            db=repo,
            guilds=guilds,
        )
        return bot, users_col, roles_col

    async def test_member_and_role_schema_builders(self) -> None:
        guild = SimpleNamespace(id=1363104385135153192, owner_id=914831312295165982, name="Moonys")
        r1 = _fake_role(111, "@everyone", 0, 0, guild)
        r2 = _fake_role(222, "Event Manager", 0xC8B6FF, 5, guild)
        member = _fake_member(
            guild,
            user_id=914831312295165982,
            username="silo",
            global_name="Silo",
            display_name="👑 Silo",
            roles=[r1, r2],
            bot=False,
        )

        mdoc = build_member_cache_doc(guild, member, now=1700000000.5)
        self.assertEqual(mdoc["guild_id"], 1363104385135153192)
        self.assertEqual(mdoc["user_id"], 914831312295165982)
        self.assertEqual(mdoc["username"], "silo")
        self.assertEqual(mdoc["global_name"], "Silo")
        self.assertEqual(mdoc["display_name"], "👑 Silo")
        self.assertTrue(mdoc["avatar_url"].endswith("?size=128"))
        self.assertEqual(mdoc["role_ids"], [111, 222])
        self.assertTrue(mdoc["is_guild_owner"])
        self.assertFalse(mdoc["is_bot"])
        self.assertEqual(mdoc["updated_at"], 1700000000.5)

        rdoc = build_role_cache_doc(guild, r2, now=1700000000.5)
        self.assertEqual(
            rdoc,
            {
                "guild_id": 1363104385135153192,
                "role_id": 222,
                "name": "Event Manager",
                "color": 0xC8B6FF,
                "position": 5,
                "updated_at": 1700000000.5,
            },
        )

    async def test_startup_bulk_sync_populates_members_and_roles(self) -> None:
        guild = SimpleNamespace(
            id=1363104385135153192,
            owner_id=914831312295165982,
            name="Moonys",
            members=[],
            roles=[],
        )
        role_admin = _fake_role(501, "Moonys Staff", 0x38BDF8, 10, guild)
        guild.roles = [role_admin]
        m1 = _fake_member(
            guild,
            914831312295165982,
            "silo",
            "Silo Owner",
            global_name="Silo",
            roles=[role_admin],
        )
        m2 = _fake_member(
            guild,
            123456789012345678,
            "luna",
            "Luna Ánh Trăng",
            global_name="Luna",
            roles=[],
        )
        guild.members = [m1, m2]

        bot, users_col, roles_col = self._build_mongo_bot([guild])
        # Put a stale role in roles_col to verify cleanup
        roles_col.docs[(guild.id, 999)] = {"guild_id": guild.id, "role_id": 999, "name": "Old"}

        cog = WebSync(bot)
        await cog.on_ready()

        self.assertEqual(len(users_col.docs), 2)
        self.assertEqual(
            users_col.docs[(guild.id, 123456789012345678)]["display_name"],
            "Luna Ánh Trăng",
        )
        self.assertTrue(users_col.docs[(guild.id, 914831312295165982)]["is_guild_owner"])
        self.assertIn((guild.id, 501), roles_col.docs)
        self.assertNotIn((guild.id, 999), roles_col.docs)

    async def test_member_and_user_events_skip_noops_and_sync_deltas(self) -> None:
        guild = SimpleNamespace(
            id=1363104385135153192,
            owner_id=914831312295165982,
            name="Moonys",
            members=[],
            roles=[],
        )
        role_ev = _fake_role(777, "Event Manager", 0x34D399, 4, guild)
        before = _fake_member(guild, 888, "hana", "Hana", roles=[])
        same = _fake_member(guild, 888, "hana", "Hana", roles=[])
        changed = _fake_member(guild, 888, "hana", "🌸 Hana", roles=[role_ev])
        guild.get_member = lambda uid: changed if uid == 888 else None

        bot, users_col, roles_col = self._build_mongo_bot([guild])
        cog = WebSync(bot)

        # Unchanged member update -> 0 writes
        await cog.on_member_update(before, same)
        self.assertEqual(users_col.update_calls, 0)

        # Nickname + role changed -> 1 write
        await cog.on_member_update(before, changed)
        self.assertEqual(users_col.update_calls, 1)
        self.assertEqual(users_col.docs[(guild.id, 888)]["display_name"], "🌸 Hana")
        self.assertEqual(users_col.docs[(guild.id, 888)]["role_ids"], [777])

        # User avatar update -> updates mutual guild member
        user_before = SimpleNamespace(
            id=888,
            name="hana",
            global_name="Hana",
            display_avatar=_fake_avatar("https://cdn.discordapp.com/avatars/888/old.png"),
        )
        user_after = SimpleNamespace(
            id=888,
            name="hana_new",
            global_name="Hana",
            display_avatar=_fake_avatar("https://cdn.discordapp.com/avatars/888/new.png"),
        )
        await cog.on_user_update(user_before, user_after)
        self.assertEqual(users_col.update_calls, 2)

        # Role create & delete events
        await cog.on_guild_role_create(role_ev)
        self.assertIn((guild.id, 777), roles_col.docs)
        await cog.on_guild_role_delete(role_ev)
        self.assertNotIn((guild.id, 777), roles_col.docs)

    async def test_sqlite_repository_is_clean_noop(self) -> None:
        guild = SimpleNamespace(id=1, owner_id=2, name="Local", members=[], roles=[])
        bot = SimpleNamespace(db=SimpleNamespace(), guilds=[guild])
        cog = WebSync(bot)  # type: ignore[arg-type]
        self.assertEqual(await cog.sync_all_guilds(), 0)


if __name__ == "__main__":
    unittest.main()
