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

    async def test_web_bot_all_targets_fast_prefix_parsing_and_persistence(self) -> None:
        from dataclasses import asdict

        from bot.cogs.admin import parse_lock_invocation
        from bot.database.adapter import _GUILD_CONFIG_FIELDS

        # Pure parser cases for fast prefix syntax
        self.assertEqual(
            parse_lock_invocation("web", "bảo", "trì"),
            ("web", "on", "bảo trì"),
        )
        self.assertEqual(
            parse_lock_invocation("web", "off", None),
            ("web", "off", None),
        )
        self.assertEqual(
            parse_lock_invocation("web", "unlock", None),
            ("web", "off", None),
        )
        self.assertEqual(
            parse_lock_invocation("web", "mở", None),
            ("web", "off", None),
        )
        self.assertEqual(
            parse_lock_invocation("web", None, None),
            ("web", "toggle", None),
        )
        self.assertEqual(
            parse_lock_invocation("bot", "bảo", "trì hệ thống"),
            ("bot", "on", "bảo trì hệ thống"),
        )
        self.assertEqual(
            parse_lock_invocation("all", "bảo", "trì toàn hệ thống"),
            ("all", "on", "bảo trì toàn hệ thống"),
        )
        self.assertEqual(
            parse_lock_invocation("bảo", "trì", "đột xuất"),
            ("bot", "on", "bảo trì đột xuất"),
        )

        admin_cog = self.bot.get_cog("Admin")
        assert admin_cog is not None

        # 1. `mlock web bảo trì` -> locks Web ONLY, records actor & ISO UTC timestamp, keeps Bot open
        srv_ctx = self._ctx(self.server_owner)
        await admin_cog.lock.callback(
            admin_cog, srv_ctx, "web", "bảo", None, reason="trì"
        )
        cfg = await self.bot.db.config(self.guild.id)
        self.assertTrue(cfg.web_locked)
        self.assertEqual(cfg.web_lock_reason, "bảo trì")
        self.assertEqual(cfg.web_locked_by, self.server_owner.id)
        self.assertIsNotNone(cfg.web_locked_at)
        self.assertFalse(cfg.bot_commands_locked)

        # Confirmation card shows BOTH targets cleanly in V2
        v2_view = srv_ctx.send.await_args.kwargs["view"]
        rendered = extract_v2_text(v2_view)
        self.assertIn("Moonys BOT:", rendered)
        self.assertIn("🟢 Hoạt động", rendered)
        self.assertIn("Moonys Web (/moonys):", rendered)
        self.assertIn("🔒 Đang khóa", rendered)
        self.assertIn("bảo trì", rendered)
        self.assertIn("<#1576602259356262440>", rendered)

        # Smart rule: calling `mlock web bảo trì nâng cấp` while already locked updates reason & stays locked
        await admin_cog.lock.callback(
            admin_cog, srv_ctx, "web", "bảo", None, reason="trì nâng cấp"
        )
        cfg = await self.bot.db.config(self.guild.id)
        self.assertTrue(cfg.web_locked)
        self.assertEqual(cfg.web_lock_reason, "bảo trì nâng cấp")

        # Crucial: `web_locked = True` MUST NOT falsely block Discord bot commands for regular members!
        member_ctx = self._ctx(self.regular_member)
        self.assertTrue(await command_guard(member_ctx))
        member_ctx.send.assert_not_awaited()
        member_inter = self._inter(self.regular_member)
        self.assertTrue(await self.bot.tree.interaction_check(member_inter))
        member_inter.response.send_message.assert_not_awaited()

        # 2. `mlock web off` unlocks Web and clears metadata
        await admin_cog.lock.callback(admin_cog, srv_ctx, "web", "off", None)
        cfg = await self.bot.db.config(self.guild.id)
        self.assertFalse(cfg.web_locked)
        self.assertIsNone(cfg.web_locked_by)
        self.assertIsNone(cfg.web_locked_at)

        # 3. `mlock all bảo trì toàn hệ thống` locks BOTH Bot & Web
        bot_ctx = self._ctx(self.bot_owner)
        await admin_cog.lock.callback(
            admin_cog, bot_ctx, "all", "bảo", None, reason="trì toàn hệ thống"
        )
        cfg = await self.bot.db.config(self.guild.id)
        self.assertTrue(cfg.bot_commands_locked)
        self.assertEqual(cfg.bot_lock_reason, "bảo trì toàn hệ thống")
        self.assertTrue(cfg.web_locked)
        self.assertEqual(cfg.web_lock_reason, "bảo trì toàn hệ thống")
        self.assertEqual(cfg.web_locked_by, self.bot_owner.id)

        # 4. `munlock web` unlocks ONLY Web while keeping Bot locked
        await admin_cog.unlock.callback(admin_cog, srv_ctx, "web")
        cfg = await self.bot.db.config(self.guild.id)
        self.assertFalse(cfg.web_locked)
        self.assertTrue(cfg.bot_commands_locked)

        # 5. `munlock all` unlocks both cleanly
        await admin_cog.unlock.callback(admin_cog, bot_ctx, "all")
        cfg = await self.bot.db.config(self.guild.id)
        self.assertFalse(cfg.web_locked)
        self.assertFalse(cfg.bot_commands_locked)

        # 6. SQLite restart persistence for web_locked fields
        with TemporaryDirectory() as tmp:
            settings = Settings(
                "offline", "m!", "", "test", Path(tmp) / "web_lock.sqlite3", None
            )
            repo = await open_repository(settings)
            try:
                await repo.configure(
                    self.guild.id,
                    web_locked=True,
                    web_lock_reason="Bảo trì Web Moonys",
                    web_locked_by=909,
                    web_locked_at="2026-12-15T14:00:00+00:00",
                )
            finally:
                await repo.close()

            reopened = await open_repository(settings)
            try:
                loaded = await reopened.config(self.guild.id)
                self.assertTrue(loaded.web_locked)
                self.assertEqual(loaded.web_lock_reason, "Bảo trì Web Moonys")
                self.assertEqual(loaded.web_locked_by, 909)
                self.assertEqual(loaded.web_locked_at, "2026-12-15T14:00:00+00:00")
            finally:
                await reopened.close()

        # 7. MongoDB payload serialization round-trip preserves all web_locked fields
        for field_name in (
            "web_locked",
            "web_lock_reason",
            "web_locked_by",
            "web_locked_at",
        ):
            self.assertIn(field_name, _GUILD_CONFIG_FIELDS)
        doc = asdict(
            GuildConfig(
                self.guild.id,
                web_locked=True,
                web_lock_reason="Mongo sync test",
                web_locked_by=1234,
                web_locked_at="2026-12-15T14:05:00+00:00",
            )
        )
        self.assertTrue(doc["web_locked"])
        self.assertEqual(doc["web_lock_reason"], "Mongo sync test")
        self.assertEqual(doc["web_locked_by"], 1234)
        self.assertEqual(doc["web_locked_at"], "2026-12-15T14:05:00+00:00")
        restored = GuildConfig(
            **{k: v for k, v in doc.items() if k in _GUILD_CONFIG_FIELDS}
        )
        self.assertTrue(restored.web_locked)
        self.assertEqual(restored.web_lock_reason, "Mongo sync test")
        self.assertEqual(restored.web_locked_by, 1234)
        self.assertEqual(restored.web_locked_at, "2026-12-15T14:05:00+00:00")

