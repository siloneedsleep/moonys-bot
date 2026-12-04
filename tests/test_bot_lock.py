from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.adapter import open_repository
from bot.database.models import (
    DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID,
    DEFAULT_BOT_LOCK_REASON,
    GuildConfig,
)
from bot.main import Moonys
from bot.ui.v2_factory import V2Palette, extract_v2_text
from bot.utils.checks import BotCommandsLockedError, command_guard
from bot.utils.discord_io import RankDenied


class BotLockTests(unittest.IsolatedAsyncioTestCase):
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

        self.guild = MagicMock(spec=discord.Guild, id=ALLOWED_GUILD_ID, owner_id=909)
        self.guild.name = "Moonys Official"
        self.guild.icon = None
        self.guild.channels = []
        self.guild.roles = []
        self.guild.me = MagicMock(spec=discord.Member, id=500, bot=True)

        self.channel = MagicMock(spec=discord.TextChannel, id=201)
        self.channel.guild = self.guild
        self.channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        self.guild.channels = [self.channel]

        self.bot_owner = self._member(1234)
        self.server_owner = self._member(909)
        self.admin_member = self._member(88, admin=True)
        self.regular_member = self._member(41)

    def _member(self, uid: int, *, admin: bool = False) -> MagicMock:
        m = MagicMock(spec=discord.Member, id=uid, bot=False, mention=f"<@{uid}>")
        m.display_name = f"Member{uid}"
        m.guild = self.guild
        m.roles = []
        m.guild_permissions = (
            discord.Permissions(administrator=True)
            if admin
            else discord.Permissions.none()
        )
        return m

    def _ctx(self, author: discord.Member) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.channel
        ctx.author = author
        ctx.interaction = None
        ctx.command = self.bot.get_command("bal")
        ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
        return ctx

    def _inter(self, author: discord.Member) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild_id = self.guild.id
        inter.guild = self.guild
        inter.channel = self.channel
        inter.user = author
        inter.type = discord.InteractionType.application_command
        inter.command = self.bot.tree.get_command("bal")
        inter.response.is_done.return_value = False
        inter.response.send_message = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    async def test_config_defaults_and_sqlite_restart_persistence(self) -> None:
        cfg = GuildConfig(self.guild.id)
        self.assertFalse(cfg.bot_commands_locked)
        self.assertEqual(cfg.bot_lock_reason, DEFAULT_BOT_LOCK_REASON)
        self.assertEqual(
            cfg.bot_lock_notice_channel_id, DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID
        )
        self.assertEqual(DEFAULT_BOT_LOCK_NOTICE_CHANNEL_ID, 1576602259356262440)

        with TemporaryDirectory() as tmp:
            settings = Settings(
                "offline", "m!", "", "test", Path(tmp) / "lock.sqlite3", None
            )
            repo = await open_repository(settings)
            try:
                await repo.configure(
                    self.guild.id,
                    bot_commands_locked=True,
                    bot_lock_reason="Nâng cấp cụm máy chủ",
                )
            finally:
                await repo.close()

            reopened = await open_repository(settings)
            try:
                loaded = await reopened.config(self.guild.id)
                self.assertTrue(loaded.bot_commands_locked)
                self.assertEqual(loaded.bot_lock_reason, "Nâng cấp cụm máy chủ")
                self.assertEqual(
                    loaded.bot_lock_notice_channel_id, 1576602259356262440
                )
            finally:
                await reopened.close()

    async def test_commands_aliases_and_owner_permissions(self) -> None:
        lock_cmd = self.bot.get_command("lock")
        unlock_cmd = self.bot.get_command("unlock")
        self.assertIsNotNone(lock_cmd)
        self.assertIsNotNone(unlock_cmd)
        self.assertIsNotNone(self.bot.tree.get_command("lock"))
        self.assertIsNotNone(self.bot.tree.get_command("unlock"))
        for alias in ("botlock", "maintlock"):
            self.assertIs(self.bot.get_command(alias), lock_cmd)
        self.assertIs(self.bot.get_command("botunlock"), unlock_cmd)
        self.assertLessEqual(len(self.bot.tree.get_commands()), 100)

        admin_cog = self.bot.get_cog("Admin")
        assert admin_cog is not None

        for denied in (self.regular_member, self.admin_member):
            with self.assertRaises(RankDenied):
                await admin_cog.lock.callback(admin_cog, self._ctx(denied), "on")
            with self.assertRaises(RankDenied):
                await admin_cog.unlock.callback(admin_cog, self._ctx(denied))

        # Server Owner locks with default notice channel 1576602259356262440
        srv_ctx = self._ctx(self.server_owner)
        await admin_cog.lock.callback(
            admin_cog, srv_ctx, "on", "Đang cập nhật phiên bản mới", None
        )
        cfg = await self.bot.db.config(self.guild.id)
        self.assertTrue(cfg.bot_commands_locked)
        self.assertEqual(cfg.bot_lock_reason, "Đang cập nhật phiên bản mới")
        self.assertEqual(cfg.bot_lock_notice_channel_id, 1576602259356262440)

        # Bot Owner unlocks via /unlock
        bot_ctx = self._ctx(self.bot_owner)
        await admin_cog.unlock.callback(admin_cog, bot_ctx)
        self.assertFalse((await self.bot.db.config(self.guild.id)).bot_commands_locked)

        # Toggle mode flips False -> True -> False
        await admin_cog.lock.callback(admin_cog, srv_ctx, "toggle", None, None)
        self.assertTrue((await self.bot.db.config(self.guild.id)).bot_commands_locked)
        await admin_cog.lock.callback(admin_cog, bot_ctx, "toggle", None, None)
        self.assertFalse((await self.bot.db.config(self.guild.id)).bot_commands_locked)

    async def test_middleware_blocks_members_with_v2_card_and_owners_bypass(self) -> None:
        await self.bot.db.configure(
            self.guild.id,
            bot_commands_locked=True,
            bot_lock_reason="Bảo trì định kỳ Moonys",
        )

        # Prefix blocked for regular member & non-owner Administrator
        for caller in (self.regular_member, self.admin_member):
            p_ctx = self._ctx(caller)
            with self.assertRaises(BotCommandsLockedError) as err:
                await command_guard(p_ctx)
            p_ctx.send.assert_awaited_once()
            view = p_ctx.send.await_args.kwargs["view"]
            self.assertIsInstance(view, discord.ui.LayoutView)
            container = view.children[0]
            self.assertIsInstance(container, discord.ui.Container)
            self.assertEqual(int(container.accent_color), int(V2Palette.WARNING))
            rendered = extract_v2_text(view)
            self.assertIn("## 🔒 MOONYS BOT ĐANG TẠM KHÓA LỆNH", rendered)
            self.assertIn("Bảo trì định kỳ Moonys", rendered)
            self.assertIn("<#1576602259356262440>", rendered)
            self.assertIn("-# ✦ Moonys Maintenance • Cảm ơn bạn đã chờ đợi!", rendered)
            # Cleanly swallowed by error handler without traceback noise
            await self.bot.on_command_error(p_ctx, err.exception)

        # Slash blocked via MoonysTree.interaction_check with ephemeral=True
        s_inter = self._inter(self.regular_member)
        with self.assertRaises(BotCommandsLockedError) as s_err:
            await self.bot.tree.interaction_check(s_inter)
        s_inter.response.send_message.assert_awaited_once()
        self.assertTrue(s_inter.response.send_message.await_args.kwargs["ephemeral"])
        s_view = s_inter.response.send_message.await_args.kwargs["view"]
        self.assertIn("<#1576602259356262440>", extract_v2_text(s_view))
        await self.bot.tree.on_error(s_inter, s_err.exception)

        # Owner Server AND Owner BOT ALWAYS bypass both Prefix and Slash
        for owner in (self.server_owner, self.bot_owner):
            o_ctx = self._ctx(owner)
            self.assertTrue(await command_guard(o_ctx))
            o_ctx.send.assert_not_awaited()

            o_inter = self._inter(owner)
            self.assertTrue(await self.bot.tree.interaction_check(o_inter))
            o_inter.response.send_message.assert_not_awaited()
