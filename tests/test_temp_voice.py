from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.cogs.temp_voice import TempVoice
from bot.config import Settings
from bot.database.adapter import open_repository
from bot.database.models import TempVoiceConfig, TempVoiceRoom, TempVoiceUserPreset
from bot.main import Moonys
from bot.services.temp_voice import (
    TempVoiceEngine,
    clamp_bitrate,
    protected_target,
    room_name,
    room_overwrites,
)
from bot.ui.temp_voice_v2 import BUTTONS, TempVoiceButton, room_panel
from bot.utils.security_helpers import Locks


class TempVoicePersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_commands_and_aliases(self):
        bot = Moonys(Settings("offline", "m!", "", "test", Path(":memory:"), None))
        await bot.__aenter__()
        self.addAsyncCleanup(bot.__aexit__, None, None, None)
        with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
            await bot.setup_hook()
        command = bot.get_command("tempvoice")
        for alias in ("tv", "voice", "room"):
            self.assertIs(bot.get_command(alias), command)
        group = bot.tree.get_command("tempvoice")
        self.assertIsNotNone(group.get_command("setup"))
        self.assertIsNotNone(group.get_command("claim"))
        self.assertLessEqual(len(bot.tree.get_commands()), 100)

    async def test_persistence_and_lookup(self):
        with TemporaryDirectory() as directory:
            settings = Settings("offline", "m!", "", "test", Path(directory) / "voice.sqlite3", None)
            repo = await open_repository(settings)
            try:
                config = await repo.get_temp_voice_config(1)
                config.hub_channel_id = 20
                await repo.upsert_temp_voice_config(config)
                room = TempVoiceRoom(1, 30, owner_id=40, name="Test")
                await repo.create_temp_voice_room(room)
                await repo.upsert_temp_voice_preset(TempVoiceUserPreset(1, 40, room_name="Tên riêng"))
                self.assertEqual((await repo.get_temp_voice_room(30)).owner_id, 40)
                self.assertEqual((await repo.get_temp_voice_room_by_owner(1, 40)).channel_id, 30)
                self.assertEqual(len(await repo.list_all_temp_voice_rooms()), 1)
            finally:
                await repo.close()
            repo = await open_repository(settings)
            try:
                self.assertEqual((await repo.get_temp_voice_config(1)).hub_channel_id, 20)
                self.assertEqual((await repo.get_temp_voice_preset(1, 40)).room_name, "Tên riêng")
                await repo.delete_temp_voice_room(30)
                self.assertIsNone(await repo.get_temp_voice_room(30))
            finally:
                await repo.close()


class TempVoiceRulesTests(unittest.TestCase):
    def test_name_and_bitrate(self):
        self.assertEqual(room_name("{user} #{count}", "An", 2), "An #2")
        self.assertEqual(len(room_name("{user}", "a" * 200, 2)), 100)
        self.assertEqual(clamp_bitrate(384000, 96000), 96000)
        self.assertEqual(clamp_bitrate(0, 96000), 8000)

    def test_locked_hidden_and_protected_users(self):
        guild = MagicMock(spec=discord.Guild)
        guild.owner_id = 1
        owner = MagicMock(spec=discord.Member, id=2, bot=False)
        owner.guild = guild
        owner.guild_permissions = discord.Permissions.none()
        target = MagicMock(spec=discord.Member, id=3, bot=False)
        target.guild = guild
        target.guild_permissions = discord.Permissions.none()
        admin = MagicMock(spec=discord.Member, id=4, bot=False)
        admin.guild = guild
        admin.guild_permissions = discord.Permissions(administrator=True)
        guild.get_member.side_effect = lambda uid: {3: target, 4: admin}.get(uid)
        preset = TempVoiceUserPreset(1, 2, locked=True, hidden=True, blocked_user_ids=[3, 4])
        overwrites = room_overwrites(guild, owner, preset, TempVoiceConfig(1))
        self.assertFalse(overwrites[guild.default_role].connect)
        self.assertFalse(overwrites[guild.default_role].view_channel)
        self.assertFalse(overwrites[target].connect)
        self.assertNotIn(admin, overwrites)
        self.assertTrue(protected_target(admin, 2))


class TempVoiceEngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guild = MagicMock(spec=discord.Guild, id=1, owner_id=7)
        self.guild.bitrate_limit = 96000
        self.category = MagicMock(spec=discord.CategoryChannel, id=20, channels=[])
        self.category.permissions_for.return_value = discord.Permissions(manage_channels=True, move_members=True, manage_roles=True)
        self.hub = MagicMock(spec=discord.VoiceChannel, id=21)
        self.channel = MagicMock(spec=discord.VoiceChannel, id=22, members=[])
        self.channel.delete = AsyncMock()
        self.guild.get_channel.side_effect = lambda uid: {20: self.category, 21: self.hub, 22: self.channel}.get(uid)
        self.guild.create_voice_channel = AsyncMock(return_value=self.channel)
        self.member = MagicMock(spec=discord.Member, id=2, bot=False, display_name="An")
        self.member.guild, self.member.voice = self.guild, MagicMock(channel=self.hub)
        self.member.move_to = AsyncMock()
        self.member.guild_permissions = discord.Permissions.none()
        self.cfg = TempVoiceConfig(1, category_id=20, hub_channel_id=21)
        self.db = MagicMock()
        self.db.get_temp_voice_config = AsyncMock(return_value=self.cfg)
        self.db.get_temp_voice_room_by_owner = AsyncMock(return_value=None)
        self.db.list_temp_voice_rooms = AsyncMock(return_value=[])
        self.db.get_temp_voice_preset = AsyncMock(return_value=None)
        self.db.create_temp_voice_room = AsyncMock()
        self.db.get_temp_voice_room = AsyncMock(return_value=None)
        self.db.delete_temp_voice_room = AsyncMock()
        self.bot = MagicMock(db=self.db, locks=Locks())
        self.bot.is_owner = AsyncMock(return_value=False)
        self.engine = TempVoiceEngine(self.bot)

    async def test_spawn_redirect_and_blacklist(self):
        room, channel = await self.engine.spawn(self.member)
        self.assertEqual((room.owner_id, channel.id), (2, 22))
        self.db.create_temp_voice_room.assert_awaited_once()
        self.member.move_to.assert_awaited_once()
        self.db.get_temp_voice_room_by_owner.return_value = room
        await self.engine.spawn(self.member)
        self.assertEqual(self.guild.create_voice_channel.await_count, 1)
        self.cfg.blacklisted_user_ids.append(2)
        self.assertIsNone(await self.engine.spawn(self.member))

    async def test_uncached_existing_room_is_fetched_before_redirect(self):
        self.db.get_temp_voice_room_by_owner.return_value = TempVoiceRoom(1, 22, owner_id=2)
        self.guild.get_channel.side_effect = lambda uid: {20: self.category, 21: self.hub}.get(uid)
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)
        result = await self.engine.spawn(self.member)
        self.assertEqual(result[1].id, 22)
        self.db.delete_temp_voice_room.assert_not_awaited()
        self.guild.create_voice_channel.assert_not_awaited()

    async def test_cleanup_and_persistent_panel(self):
        room = TempVoiceRoom(1, 22, owner_id=2, name="Phòng")
        self.db.get_temp_voice_room.return_value = room
        self.channel.members = [self.member]
        self.assertFalse(await self.engine.cleanup(self.guild, 22, grace=0))
        self.channel.members = []
        self.assertTrue(await self.engine.cleanup(self.guild, 22, grace=0))
        self.channel.delete.assert_awaited_once()
        self.db.delete_temp_voice_room.assert_awaited_once_with(22)
        panel = room_panel(room, None, "en")
        self.assertIsNone(panel.timeout)
        payload = str(panel.to_components())
        for action, _ in BUTTONS:
            self.assertIn(f"tv_{action}:22", payload)
        self.assertTrue(TempVoiceButton.__discord_ui_compiled_template__.fullmatch("tv_owner:22"))

    async def test_claim_and_protected_target(self):
        owner = MagicMock(spec=discord.Member, id=9, bot=False)
        owner.guild = self.guild
        owner.guild_permissions = discord.Permissions.none()
        room = TempVoiceRoom(1, 22, owner_id=9, name="Phòng", owner_left_at=10)
        self.db.get_temp_voice_room.return_value = room
        self.db.update_temp_voice_room = AsyncMock()
        self.guild.get_member.side_effect = lambda uid: {2: self.member, 9: owner}.get(uid)
        self.channel.set_permissions = AsyncMock()
        self.channel.overwrites_for.return_value = discord.PermissionOverwrite()
        self.channel.members = [self.member, owner]
        cog = TempVoice(self.bot)
        cog.refresh = AsyncMock()
        with patch("bot.cogs.temp_voice.check_guild_owner", AsyncMock(return_value=False)):
            with self.assertRaises(ValueError):
                await cog.change(self.guild, self.member, 22, "claim")
            self.channel.members = [self.member]
            await cog.change(self.guild, self.member, 22, "claim")
            self.assertEqual(room.owner_id, 2)
            self.assertIsNone(room.owner_left_at)
            with self.assertRaises(ValueError):
                await cog.change(self.guild, self.member, 22, "block", 2)

    async def test_creation_failure_deletes_room(self):
        response = MagicMock(status=403, reason="Forbidden")
        self.member.move_to.side_effect = discord.Forbidden(response, "failed")
        with self.assertRaises(discord.Forbidden):
            await self.engine.spawn(self.member)
        self.channel.delete.assert_awaited_once()
        self.db.delete_temp_voice_room.assert_awaited_once_with(22)

    async def test_transfer_and_admin_block_protection(self):
        target = MagicMock(spec=discord.Member, id=3, bot=False)
        target.guild = self.guild
        target.guild_permissions = discord.Permissions.none()
        admin = MagicMock(spec=discord.Member, id=4, bot=False)
        admin.guild = self.guild
        admin.guild_permissions = discord.Permissions(administrator=True)
        self.guild.get_member.side_effect = lambda uid: {2: self.member, 3: target, 4: admin}.get(uid)
        room = TempVoiceRoom(1, 22, owner_id=2, name="Phòng")
        self.db.get_temp_voice_room.return_value = room
        self.db.update_temp_voice_room = AsyncMock()
        self.channel.set_permissions = AsyncMock()
        self.channel.overwrites_for.return_value = discord.PermissionOverwrite()
        self.channel.members = [self.member, target]
        cog = TempVoice(self.bot)
        cog.refresh = AsyncMock()
        with self.assertRaises(ValueError):
            await cog.change(self.guild, self.member, 22, "block", 4)
        await cog.change(self.guild, self.member, 22, "transfer", 3)
        self.assertEqual(room.owner_id, 3)
        self.assertEqual(self.channel.set_permissions.await_count, 2)

    async def test_owner_leave_startup_and_manual_deletion(self):
        room = TempVoiceRoom(1, 22, owner_id=2, name="Phòng")
        self.db.get_temp_voice_room.return_value = room
        self.db.update_temp_voice_room = AsyncMock()
        self.db.upsert_temp_voice_config = AsyncMock()
        self.channel.members = []
        cog = TempVoice(self.bot)
        cog.refresh = AsyncMock()
        cog.engine.cleanup = AsyncMock(return_value=True)
        before, after = MagicMock(channel=self.channel), MagicMock(channel=None)
        await cog.on_voice_state_update(self.member, before, after)
        self.assertIsNotNone(room.owner_left_at)
        cog.engine.cleanup.assert_awaited_once_with(self.guild, 22)
        self.db.list_temp_voice_rooms.return_value = [room]
        self.bot.guilds = [self.guild]
        cog.engine.reconcile = AsyncMock()
        self.channel.members = [self.member]
        await cog.on_ready()
        self.assertIsNone(room.owner_left_at)
        await cog.on_ready()
        cog.engine.reconcile.assert_awaited_once()
        self.hub.guild = self.guild
        await cog.on_guild_channel_delete(self.hub)
        self.assertIsNone(self.cfg.hub_channel_id)
        self.db.upsert_temp_voice_config.assert_awaited_once()
