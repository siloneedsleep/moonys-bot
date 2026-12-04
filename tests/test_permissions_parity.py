from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.help import can_view_command, discover_commands
from bot.config import Settings
from bot.database.models import BotSettings
from bot.main import Moonys
from bot.services.accounts import is_give_limit_exempt
from bot.utils.checks import (
    check_bot_admin,
    check_bot_owner,
    check_guild_owner,
    is_owner_equivalent,
    restriction,
)
from bot.utils.discord_io import RankDenied
from bot.utils.security_helpers import DEFAULT_BOT_OWNER_ID, is_trusted_system_actor


class OwnerParityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(":memory:"),
                None,
                owner_id=1234,
            )
        )
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(return_value=False)

        self.guild = MagicMock(spec=discord.Guild, id=100, owner_id=909)
        self.guild.name = "Moonys Parity"
        self.guild.icon = None
        self.guild.channels = []
        self.guild.roles = []
        self.guild.me = MagicMock(spec=discord.Member, id=500, bot=True)

        self.channel = MagicMock(spec=discord.TextChannel, id=201)
        self.channel.guild = self.guild
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        self.guild.channels = [self.channel]

        self.bot_owner = self._member(1234)
        self.guild_owner = self._member(909)
        self.admin = self._member(88, admin=True)
        self.regular = self._member(41)

    def _member(self, uid: int, *, admin: bool = False) -> MagicMock:
        member = MagicMock(spec=discord.Member, id=uid, bot=False, mention=f"<@{uid}>")
        member.display_name = f"User{uid}"
        member.guild = self.guild
        member.roles = []
        member.guild_permissions = (
            discord.Permissions(administrator=True)
            if admin
            else discord.Permissions.none()
        )
        return member

    def _ctx(self, author: discord.Member) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.channel
        ctx.author = author
        ctx.interaction = None
        ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message, edit=AsyncMock()))
        return ctx

    def _inter(self, author: discord.Member) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild = self.guild
        inter.channel = self.channel
        inter.user = author
        inter.response.is_done.return_value = False
        inter.response.defer = AsyncMock()
        inter.edit_original_response = AsyncMock(return_value=MagicMock(spec=discord.Message))
        return inter

    async def test_owner_equivalence_matrix_and_dm_scope(self) -> None:
        for uid in (1234, DEFAULT_BOT_OWNER_ID, 909):
            self.assertTrue(await is_owner_equivalent(self.bot, self.guild, uid))
            self.assertTrue(
                await check_guild_owner(self.bot, self.guild, self._member(uid))
            )
            self.assertTrue(
                await check_bot_owner(self.bot, self._member(uid), self.guild)
            )
            self.assertTrue(
                await check_bot_admin(self.bot, self._member(uid), self.guild)
            )

        # Outside a guild (DM context), Guild Owner is NOT treated as Bot Owner
        self.assertFalse(
            await is_owner_equivalent(self.bot, None, discord.Object(id=909))
        )
        self.assertTrue(
            await is_owner_equivalent(self.bot, None, discord.Object(id=1234))
        )

        for denied in (self.admin, self.regular):
            self.assertFalse(await is_owner_equivalent(self.bot, self.guild, denied))
            self.assertFalse(await check_bot_owner(self.bot, denied, self.guild))
            self.assertFalse(await check_guild_owner(self.bot, self.guild, denied))
            self.assertFalse(await check_bot_admin(self.bot, denied, self.guild))

        # Dynamic ownership transfer follows guild.owner_id immediately
        with patch.object(self.guild, "owner_id", 41):
            self.assertTrue(await is_owner_equivalent(self.bot, self.guild, self.regular))
            self.assertFalse(
                await is_owner_equivalent(self.bot, self.guild, self.guild_owner)
            )

    async def test_command_presence_sync_admin_and_exemptions_parity(self) -> None:
        owner_cog = self.bot.get_cog("Owner")
        admin_cog = self.bot.get_cog("Admin")
        security_cog = self.bot.get_cog("Security")

        # /presence, msync, admin add, /antiraid allow BOTH Guild Owner & Owner BOT; deny non-owner Admin & regular
        for owner in (self.guild_owner, self.bot_owner):
            with patch.object(self.bot, "change_presence", AsyncMock()):
                await owner_cog.presence.callback(owner_cog, self._inter(owner))
            await owner_cog.sync.callback(owner_cog, self._ctx(owner), "check")
            g_ctx = self._ctx(owner)
            with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])) as sync_mock:
                await owner_cog.sync.callback(owner_cog, g_ctx, "guild")
                sync_mock.assert_awaited_once()
            await admin_cog.manage_admins(self._ctx(owner), "add", self._member(555))
            await security_cog.antiraid.callback(security_cog, self._ctx(owner))

        self.assertIn(555, (await self.bot.db.get(BotSettings, 0)).bot_admin_ids)

        for denied in (self.admin, self.regular):
            with self.assertRaises(RankDenied):
                await owner_cog.presence.callback(owner_cog, self._inter(denied))
            with self.assertRaises(RankDenied):
                await owner_cog.sync.callback(owner_cog, self._ctx(denied), "check")
            with self.assertRaises(RankDenied):
                await admin_cog.manage_admins(self._ctx(denied), "add", self._member(666))
            with self.assertRaises(RankDenied):
                await security_cog.antiraid.callback(security_cog, self._ctx(denied))

        # Both owners exempt from disabled Economy module & give daily limit; non-owner admin is NOT exempt from disabled module
        await self.bot.db.configure(
            self.guild.id, economy=False, mode="WHITELIST", channels=[]
        )
        for owner in (self.guild_owner, self.bot_owner):
            self.assertIsNone(
                await restriction(self.bot, owner, self.channel, "ECONOMY")
            )
            self.assertTrue(await is_give_limit_exempt(self.bot, owner))
            self.assertTrue(is_trusted_system_actor(self.bot, self.guild, owner))

        self.assertIsNotNone(
            await restriction(self.bot, self.admin, self.channel, "ECONOMY")
        )
        self.assertFalse(is_trusted_system_actor(self.bot, self.guild, self.admin))

    async def test_help_visibility_and_slash_guild_only_audit(self) -> None:
        help_cog = self.bot.get_cog("Help")
        vis_server = await help_cog._visible_commands(self.guild_owner)
        vis_bot = await help_cog._visible_commands(self.bot_owner)
        self.assertEqual(set(vis_server), set(vis_bot))

        discovered = discover_commands(self.bot)
        self.assertIn("ticket", discovered)
        for name, info in discovered.items():
            srv = await can_view_command(self.bot, info, self.guild_owner)
            bot_ok = await can_view_command(self.bot, info, self.bot_owner)
            self.assertEqual(srv, bot_ok, f"Parity mismatch on command {name}")

        # 100% top-level slash commands are guild_only=True and <= 100
        top_level = self.bot.tree.get_commands()
        self.assertLessEqual(len(top_level), 100)
        for cmd in top_level:
            self.assertTrue(
                getattr(cmd, "guild_only", False),
                f"Slash command /{cmd.name} missing guild_only=True",
            )
