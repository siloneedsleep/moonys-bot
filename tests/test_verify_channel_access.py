from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord

from bot.cogs.verify_start import VerifyStart
from bot.config import Settings
from bot.database.adapter import open_repository
from bot.database.models import GuildConfig, VerifyChannelSnapshot
from bot.utils.security_helpers import Locks


class VerifyChannelAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.db = await open_repository(Settings("offline", "!", "", "test", Path(":memory:"), None))
        self.addAsyncCleanup(self.db.close)
        self.cog = VerifyStart(MagicMock(db=self.db, locks=Locks()))
        self.guild = MagicMock(spec=discord.Guild, id=10)
        self.everyone = self.guild.default_role
        self.role = MagicMock(spec=discord.Role, id=12)
        self.guild.get_role.return_value = self.role
        self.guild.get_channel.return_value = None
        self.cfg = GuildConfig(self.guild.id)
        self.channel = MagicMock(spec=discord.TextChannel, id=11, category_id=None)
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        self.overwrites = {
            self.everyone: discord.PermissionOverwrite(send_messages=False),
            self.role: discord.PermissionOverwrite(manage_threads=False),
        }
        self.channel.overwrites_for.side_effect = lambda target: (
            discord.PermissionOverwrite.from_pair(*self.overwrites[target].pair())
        )
        self.channel.set_permissions = AsyncMock(side_effect=self.apply_overwrite)

    async def apply_overwrite(self, target, *, overwrite, reason):
        self.overwrites[target] = overwrite or discord.PermissionOverwrite()

    async def sync(self):
        return await self.cog._sync_channel_access(self.guild, self.channel, self.cfg, self.role)

    async def test_private_and_system_channels_stay_private(self) -> None:
        self.overwrites[self.everyone].view_channel = False
        for field in ("logs", "alerts", "room", "trap", "verify_channel_id"):
            with self.subTest(field=field):
                setattr(self.cfg, field, self.channel.id)
                self.assertEqual(await self.sync(), "skipped")
                setattr(self.cfg, field, 0)
        self.assertEqual(await self.sync(), "skipped")
        self.overwrites[self.everyone].view_channel = None
        self.channel.permissions_for.return_value = discord.Permissions.none()
        self.assertEqual(await self.sync(), "skipped")
        self.channel.set_permissions.assert_not_awaited()

    async def test_category_exemptions_preserve_child_and_sibling_permissions(self) -> None:
        self.channel.category_id = 123
        self.cfg.verify_exempt_channel_ids = [123]
        self.assertEqual(await self.sync(), "skipped")
        self.channel.set_permissions.assert_not_awaited()
        sibling = MagicMock(spec=discord.CategoryChannel, id=123)
        self.cfg.verify_exempt_channel_ids = [self.channel.id]
        self.assertEqual(await self.cog._sync_channel_access(self.guild, sibling, self.cfg, self.role), "skipped")
        sibling.set_permissions.assert_not_called()

    async def test_retry_and_restore_only_owned_visibility_bits(self) -> None:
        async def fail_second(target, **kwargs):
            if target is self.everyone:
                raise discord.Forbidden(MagicMock(status=403), "stopped")
            await self.apply_overwrite(target, **kwargs)

        self.channel.set_permissions.side_effect = fail_second
        with self.assertRaises(discord.Forbidden):
            await self.sync()
        self.assertTrue(self.overwrites[self.role].view_channel)
        self.assertIsNone(self.overwrites[self.everyone].view_channel)
        self.channel.set_permissions.side_effect = self.apply_overwrite
        self.cog = VerifyStart(MagicMock(db=self.db, locks=Locks()))
        self.assertEqual(await self.sync(), "locked")
        self.assertFalse(self.overwrites[self.everyone].view_channel)
        self.assertFalse(self.overwrites[self.everyone].send_messages)
        self.assertFalse(self.overwrites[self.role].manage_threads)
        self.overwrites[self.everyone].add_reactions = False
        self.overwrites[self.role].send_messages = True
        self.cfg.verify_exempt_channel_ids = [self.channel.id]
        self.assertEqual(await self.sync(), "restored")
        self.assertIsNone(self.overwrites[self.everyone].view_channel)
        self.assertIsNone(self.overwrites[self.role].view_channel)
        self.assertFalse(self.overwrites[self.everyone].send_messages)
        self.assertFalse(self.overwrites[self.everyone].add_reactions)
        self.assertFalse(self.overwrites[self.role].manage_threads)
        self.assertTrue(self.overwrites[self.role].send_messages)
        self.assertIsNone(await self.db.find(VerifyChannelSnapshot, self.guild.id, self.channel.id))

    async def test_explicit_member_role_deny_is_never_overridden(self) -> None:
        self.overwrites[self.role].view_channel = False
        self.assertEqual(await self.sync(), "skipped")
        self.channel.set_permissions.assert_not_awaited()

    async def test_deleted_role_cannot_lock_new_channels(self) -> None:
        self.assertEqual(
            await self.cog._sync_channel_access(self.guild, self.channel, self.cfg, None),
            "skipped",
        )
        self.channel.set_permissions.assert_not_awaited()
