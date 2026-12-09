from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.admin import Admin
from bot.cogs.help import can_view_command, discover_commands
from bot.config import ALLOWED_GUILD_ID, Settings
from bot.database.models import BotSettings, UserEconomy
from bot.main import Moonys
from bot.ui.v2_factory import V2Palette, extract_v2_text
from bot.utils.ban_guard import BotBannedError, parse_ban_duration_seconds
from bot.utils.discord_io import RankDenied

PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


class BotBanSystemTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "bot_ban.db"
        self.bot_owner_id = 914831312295165982
        self.guild_owner_id = 777000111222333444
        self.settings = Settings(
            "offline",
            "m!",
            "",
            "test",
            self.db_path,
            None,
            owner_id=self.bot_owner_id,
        )
        self.bot = Moonys(self.settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(
            side_effect=lambda u: getattr(u, "id", None) == self.bot_owner_id
        )

        self.guild = MagicMock(
            spec=discord.Guild,
            id=ALLOWED_GUILD_ID,
            owner_id=self.guild_owner_id,
            icon=None,
        )
        self.guild.name = "Moonys Guard HQ"
        self.channel = MagicMock(spec=discord.TextChannel, id=601, guild=self.guild)
        self.channel.permissions_for.return_value = discord.Permissions.all()
        self.channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=88001)
        )
        self.log_channel = MagicMock(spec=discord.TextChannel, id=602, guild=self.guild)
        self.log_channel.send = AsyncMock(
            return_value=MagicMock(spec=discord.Message, id=88002)
        )
        self.guild.get_channel.side_effect = lambda cid: (
            self.log_channel
            if cid == 602
            else (self.channel if cid == 601 else None)
        )
        await self.bot.db.configure(self.guild.id, logs=602)

        self.owner_bot = self._member(self.bot_owner_id, "SiloOwnerBot")
        self.owner_server = self._member(self.guild_owner_id, "GuildOwner")
        self.admin_one = self._member(100000000000000301, "AdminOne")
        self.admin_two = self._member(100000000000000302, "AdminTwo")
        self.alice = self._member(100000000000000401, "Alice")
        self.bob = self._member(100000000000000402, "Bob")
        self.bot_member = self._member(100000000000000999, "HelperBot", is_bot=True)

        members_by_id = {
            m.id: m
            for m in (
                self.owner_bot,
                self.owner_server,
                self.admin_one,
                self.admin_two,
                self.alice,
                self.bob,
                self.bot_member,
            )
        }
        self.guild.get_member.side_effect = lambda uid: members_by_id.get(uid)
        self.bot.get_guild = MagicMock(return_value=self.guild)

        await self.bot.db.save(
            BotSettings(0, 0, bot_admin_ids=[self.admin_one.id, self.admin_two.id])
        )

        self.admin_cog = self.bot.cog(Admin)
        self.now = 1_800_000_000.0
        self.bot.ledger.clock = lambda: self.now

    def _member(self, uid: int, name: str, *, is_bot: bool = False) -> MagicMock:
        m = MagicMock(spec=discord.Member, id=uid, bot=is_bot, guild=self.guild)
        m.name = name.lower()
        m.display_name = name
        m.mention = f"<@{uid}>"
        m.roles = []
        m.display_avatar = MagicMock()
        m.display_avatar.url = "https://cdn.discordapp.com/embed/avatars/0.png"
        m.guild_permissions = discord.Permissions.none()
        return m

    def _ctx(
        self,
        author: MagicMock,
        *,
        slash: bool = False,
        command_name: str | None = None,
    ) -> MagicMock:
        ctx = MagicMock(spec=commands.Context)
        ctx.bot = self.bot
        ctx.guild = self.guild
        ctx.channel = self.channel
        ctx.author = author
        ctx.interaction = MagicMock(spec=discord.Interaction) if slash else None
        ctx.command = self.bot.get_command(command_name) if command_name else None
        ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message, id=88010))
        ctx._moonys_ban_checked = False
        return ctx

    def _slash_interaction(
        self, user: MagicMock, slash_command_name: str
    ) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.client = self.bot
        inter.guild_id = ALLOWED_GUILD_ID
        inter.guild = self.guild
        inter.channel = self.channel
        inter.user = user
        inter.type = discord.InteractionType.application_command
        parts = slash_command_name.split()
        cmd = self.bot.tree.get_command(parts[0])
        if len(parts) > 1 and cmd is not None and hasattr(cmd, "get_command"):
            cmd = cmd.get_command(parts[1])
        inter.command = cmd
        inter.response = MagicMock()
        inter.response.is_done.return_value = False
        inter.response.send_message = AsyncMock()
        return inter

    async def test_duration_parsing_sqlite_persistence_and_hierarchy_protections(
        self,
    ) -> None:
        self.assertEqual(parse_ban_duration_seconds("24h"), 86_400)
        self.assertEqual(parse_ban_duration_seconds("7d"), 7 * 86_400)
        self.assertIsNone(parse_ban_duration_seconds("perm"))
        self.assertIsNone(parse_ban_duration_seconds("vĩnh viễn"))
        self.assertIsNone(parse_ban_duration_seconds("0"))

        # Regular member cannot run /banbot or /unbanbot
        with self.assertRaises(RankDenied):
            await self.admin_cog.banbot.callback(
                self.admin_cog, self._ctx(self.alice), self.bob
            )
        with self.assertRaises(RankDenied):
            await self.admin_cog.unbanbot.callback(
                self.admin_cog, self._ctx(self.alice), self.bob
            )

        # Self-ban, Bot target, Owner BOT target, Owner Server target, and Admin->Admin blocked
        for actor, target, expected_snippet in (
            (self.admin_one, self.admin_one, "tự cấm"),
            (self.admin_one, self.bot_member, "tài khoản Bot"),
            (self.admin_one, self.owner_bot, "Owner BOT"),
            (self.admin_one, self.owner_server, "Owner Server"),
            (self.admin_one, self.admin_two, "Bot Admin khác"),
        ):
            ctx = self._ctx(actor, slash=True)
            await self.admin_cog.banbot.callback(
                self.admin_cog, ctx, target, "full", "24h", reason="Test hierarchy"
            )
            text = extract_v2_text(ctx.send.await_args.kwargs["view"])
            self.assertIn(expected_snippet, text)
            self.assertIsNone(
                await self.bot.db.get_active_bot_ban(
                    self.guild.id, target.id, now=self.now
                )
            )

        # Owner Server CAN ban a Bot Admin cleanly
        owner_ctx = self._ctx(self.owner_server, slash=True)
        await self.admin_cog.banbot.callback(
            self.admin_cog,
            owner_ctx,
            self.admin_two,
            "economy",
            "7d",
            reason="Lạm quyền kinh tế",
        )
        admin_ban = await self.bot.db.get_active_bot_ban(
            self.guild.id, self.admin_two.id, now=self.now
        )
        self.assertIsNotNone(admin_ban)
        assert admin_ban is not None
        self.assertEqual(admin_ban.scope, "economy")
        self.assertAlmostEqual(admin_ban.expires_at or 0.0, self.now + 7 * 86_400)
        self.log_channel.send.assert_awaited_once()

        # Non-owner Bot Admin cannot unban another Bot Admin
        bad_unban_ctx = self._ctx(self.admin_one, slash=True)
        await self.admin_cog.unbanbot.callback(
            self.admin_cog, bad_unban_ctx, self.admin_two
        )
        self.assertIn(
            "Bot Admin",
            extract_v2_text(bad_unban_ctx.send.await_args.kwargs["view"]),
        )
        self.assertIsNotNone(
            await self.bot.db.get_active_bot_ban(
                self.guild.id, self.admin_two.id, now=self.now
            )
        )

        # Owner lifts the ban on AdminTwo cleanly
        ok_unban_ctx = self._ctx(self.owner_bot)
        await self.admin_cog.unbanbot.callback(
            self.admin_cog, ok_unban_ctx, self.admin_two, reason="Đã nhắc nhở"
        )
        unban_view = ok_unban_ctx.send.await_args.kwargs["view"]
        self.assertIn("Đã Gỡ Lệnh Cấm Moonys BOT", extract_v2_text(unban_view))
        accent = getattr(
            unban_view.children[0].accent_color,
            "value",
            unban_view.children[0].accent_color,
        )
        self.assertEqual(accent, int(V2Palette.SUCCESS))
        self.assertIsNone(
            await self.bot.db.get_active_bot_ban(
                self.guild.id, self.admin_two.id, now=self.now
            )
        )

    async def test_full_ban_blocks_all_commands_and_precedes_debt_guard(self) -> None:
        # Even if Alice is also in debt (-500 MC), Full Ban takes priority over debt_guard!
        await self.bot.db.save(
            UserEconomy(self.guild.id, self.alice.id, wallet=-500)
        )
        ban_ctx = self._ctx(self.admin_one)
        await self.admin_cog.banbot.callback(
            self.admin_cog,
            ban_ctx,
            self.alice,
            "full",
            "perm",
            reason="Spam phá hoại bot",
        )
        ban_view = ban_ctx.send.await_args.kwargs["view"]
        ban_text = extract_v2_text(ban_view)
        self.assertIn("Đã Áp Dụng Lệnh Cấm Moonys BOT", ban_text)
        self.assertIn("Vĩnh viễn", ban_text)
        self.assertEqual(
            getattr(
                ban_view.children[0].accent_color,
                "value",
                ban_view.children[0].accent_color,
            ),
            int(V2Palette.DANGER),
        )

        # 100% of commands (both economy & utility like help/ask/miniapp) are blocked on Prefix & Slash
        for cmd_name in ("daily", "slots", "help", "ask", "profile", "miniapp"):
            cmd = self.bot.get_command(cmd_name)
            self.assertIsNotNone(cmd)
            assert cmd is not None
            p_ctx = self._ctx(self.alice, command_name=cmd_name)
            with self.assertRaises(BotBannedError):
                await cmd.can_run(p_ctx)
            p_card = extract_v2_text(p_ctx.send.await_args.kwargs["view"])
            self.assertIn("Tài Khoản Đã Bị Cấm Sử Dụng Moonys BOT", p_card)
            self.assertIn("Spam phá hoại bot", p_card)
            self.assertEqual(p_ctx.send.await_args.kwargs.get("delete_after"), 12.0)

            s_inter = self._slash_interaction(self.alice, cmd_name)
            with self.assertRaises(BotBannedError):
                await self.bot.tree.interaction_check(s_inter)
            s_kw = s_inter.response.send_message.await_args.kwargs
            self.assertTrue(s_kw.get("ephemeral"))
            self.assertIn(
                "Tài Khoản Đã Bị Cấm Sử Dụng Moonys BOT",
                extract_v2_text(s_kw["view"]),
            )

        # /unbanbot by Bot Admin lifts Alice's permanent ban immediately
        await self.admin_cog.unbanbot.callback(
            self.admin_cog, self._ctx(self.admin_one), self.alice
        )
        help_cmd = self.bot.get_command("help")
        assert help_cmd is not None
        self.assertTrue(
            await help_cmd.can_run(self._ctx(self.alice, command_name="help"))
        )

    async def test_economy_ban_blocks_economy_allows_utility_and_auto_expires(
        self,
    ) -> None:
        await self.admin_cog.banbot.callback(
            self.admin_cog,
            self._ctx(self.admin_one),
            self.bob,
            "economy",
            "24h",
            reason="Cày clone chuyển tiền",
        )
        active_list = await self.bot.db.list_active_bot_bans(
            self.guild.id, now=self.now
        )
        self.assertEqual(len(active_list), 1)
        self.assertEqual(active_list[0].user_id, self.bob.id)
        self.assertEqual(active_list[0].scope, "economy")

        # Economy, gambling, marriage, loan, giftcode, zoo, quests, winter, tet, leaderboard -> BLOCKED
        for econ_cmd_name in (
            "bal",
            "daily",
            "work",
            "give",
            "shop",
            "rob",
            "voan",
            "redeem",
            "slots",
            "coinflip",
            "blackjack",
            "marry",
            "hunt",
            "quests",
            "giftbox",
            "baucua",
            "leaderboard",
        ):
            cmd = self.bot.get_command(econ_cmd_name)
            self.assertIsNotNone(cmd, f"Missing command {econ_cmd_name}")
            assert cmd is not None
            ctx = self._ctx(self.bob, command_name=econ_cmd_name)
            with self.assertRaises(BotBannedError):
                await cmd.can_run(ctx)
            blocked_text = extract_v2_text(ctx.send.await_args.kwargs["view"])
            self.assertIn("Tài Khoản Đã Bị Cấm Chức Năng Economy", blocked_text)
            self.assertIn("Cày clone chuyển tiền", blocked_text)

        # Non-economy utility / fun commands -> ALLOWED
        for util_cmd_name in (
            "help",
            "ask",
            "avatar",
            "serverinfo",
            "profile",
            "miniapp",
        ):
            cmd = self.bot.get_command(util_cmd_name)
            self.assertIsNotNone(cmd, f"Missing utility command {util_cmd_name}")
            assert cmd is not None
            self.assertTrue(
                await cmd.can_run(self._ctx(self.bob, command_name=util_cmd_name))
            )
            s_inter = self._slash_interaction(self.bob, util_cmd_name)
            self.assertTrue(await self.bot.tree.interaction_check(s_inter))

        # Advance clock past 24h timeout -> automatic instantaneous unlock!
        self.now += 86_401.0
        daily_cmd = self.bot.get_command("daily")
        assert daily_cmd is not None
        self.assertTrue(
            await daily_cmd.can_run(self._ctx(self.bob, command_name="daily"))
        )
        self.assertIsNone(
            await self.bot.db.get_active_bot_ban(
                self.guild.id, self.bob.id, now=self.now
            )
        )
        self.assertEqual(
            await self.bot.db.list_active_bot_bans(self.guild.id, now=self.now), []
        )

    async def test_slash_limit_aliases_help_and_locale_parity(self) -> None:
        slash_cmds = self.bot.tree.get_commands()
        self.assertLessEqual(len(slash_cmds), 100)
        self.assertIsNotNone(self.bot.tree.get_command("banbot"))
        self.assertIsNotNone(self.bot.tree.get_command("unbanbot"))

        ban_cmd = self.bot.get_command("banbot")
        unban_cmd = self.bot.get_command("unbanbot")
        self.assertIsNotNone(ban_cmd)
        self.assertIsNotNone(unban_cmd)
        for alias in ("botban", "bban"):
            self.assertIs(self.bot.get_command(alias), ban_cmd)
        for alias in ("unbotban", "ubb"):
            self.assertIs(self.bot.get_command(alias), unban_cmd)

        all_tokens = [
            tok.lower()
            for cmd in self.bot.commands
            for tok in (cmd.name, *cmd.aliases)
        ]
        self.assertEqual(len(all_tokens), len(set(all_tokens)))

        infos = discover_commands(self.bot)
        for name in ("banbot", "unbanbot"):
            self.assertIn(name, infos)
            self.assertEqual(infos[name].cog_name, "Admin")
            self.assertFalse(await can_view_command(self.bot, infos[name], self.alice))
            self.assertTrue(
                await can_view_command(self.bot, infos[name], self.admin_one)
            )

        root = Path(__file__).resolve().parents[1] / "bot" / "locales"
        vi_map = json.loads((root / "vi.json").read_text(encoding="utf-8"))
        en_map = json.loads((root / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(vi_map.keys()), set(en_map.keys()))
        for key, vi_val in vi_map.items():
            self.assertEqual(
                set(PLACEHOLDER_RE.findall(vi_val)),
                set(PLACEHOLDER_RE.findall(en_map[key])),
                f"Placeholder mismatch in {key}",
            )


if __name__ == "__main__":
    unittest.main()
