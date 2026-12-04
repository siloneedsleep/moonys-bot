from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from bot.config import Settings
from bot.main import Moonys
from bot.ui.staff_info_v2 import staff_card
from bot.utils.staff_directory import (
    TIERS,
    normalize_role_name,
    role_tier,
    staff_directory,
)


def role(role_id, name, position=1, *, managed=False, tags=None, default=False, **permissions):
    return SimpleNamespace(id=role_id, name=name, position=position, managed=managed, tags=tags,
                           is_default=lambda: default, permissions=SimpleNamespace(**permissions), mention=f"<@&{role_id}>")


def member(member_id, name, *roles, bot=False, status=discord.Status.offline):
    return SimpleNamespace(id=member_id, display_name=name, roles=roles, bot=bot, status=status)


class StaffTests(unittest.IsolatedAsyncioTestCase):
    def test_normalization_and_exclusion(self):
        self.assertEqual(normalize_role_name("✦ Ban Quản Trị ✦"), "ban quan tri")
        self.assertEqual(normalize_role_name("🛡️ Staff Team"), "staff team")
        for name in ("Staff Team", "🛡️ Staff Team", "staff-team", "Staff Team Moonys"):
            self.assertIsNone(role_tier(role(1, name, administrator=True)))
        for divider in ("────────", "════════", "━━━━━━━━", "••••••••"):
            self.assertIsNone(role_tier(role(10, divider, administrator=True)))
        for item in (role(2, "Admin", managed=True), role(3, "Admin", tags=object()), role(4, "Admin", default=True)):
            self.assertIsNone(role_tier(item))
        self.assertIsNone(role_tier(role(5, "Modern")))
        self.assertEqual(role_tier(role(11, "Co-Owner")), "board")
        self.assertEqual(role_tier(role(12, "Đồng Sáng Lập")), "board")
        self.assertEqual(role_tier(role(13, "Tech")), "developer")
        self.assertEqual(role_tier(role(14, "QTV")), "admin")
        self.assertEqual(role_tier(role(15, "Nhân Viên Thử Việc")), "staff")

    def test_hierarchy_owners_dedup_and_order(self):
        board = role(1, "✦ Ban Quản Trị ✦", 5)
        dev = role(2, "Developer", 6, administrator=True)
        admin = role(3, "Some Role", 7, manage_roles=True)
        staff = role(4, "Helper", 8)
        umbrella = role(5, "Staff Team", 50, administrator=True)
        people = [member(1, "Bot owner", board, dev, admin, staff, umbrella), member(2, "Server owner", staff),
                  member(3, "Board", board, dev), member(4, "Developer", dev, admin),
                  member(5, "Admin", admin, staff), member(6, "Staff", staff),
                  member(7, "Regular", umbrella), member(8, "Robot", admin, bot=True),
                  member(9, "Second board", role(9, "HĐQT", 10))]
        guild = SimpleNamespace(members=people, owner_id=2, name="Guild", icon=None)
        tiers = staff_directory(guild, {1})
        self.assertEqual(list(tiers), list(TIERS))
        self.assertEqual([[entry.member.id for entry in tiers[tier]] for tier in TIERS], [[1, 2], [9, 3], [4], [5], [6]])
        card_dual = str(staff_card(guild, SimpleNamespace(display_name="Caller"), tiers, "vi", presence_available=True).to_components())
        self.assertIn("Owner BOT", card_dual)
        self.assertIn("Owner Server", card_dual)
        guild.owner_id = 1
        combined_tiers = staff_directory(guild, {1})
        combined = combined_tiers["owner"][0]
        self.assertTrue(combined.bot_owner and combined.server_owner)
        combined_card = str(staff_card(guild, SimpleNamespace(display_name="Caller"), combined_tiers, "vi", presence_available=True).to_components())
        self.assertIn("Owner Server & Owner BOT", combined_card)

    async def test_card_limits_presence_and_mentions(self):
        staff = role(10000000000000000001, "Mod")
        members = [member(i + 10000000000000000000, "x", staff) for i in range(80)]
        guild = SimpleNamespace(members=members, owner_id=0, name="Guild", icon=None)
        tiers = staff_directory(guild, set())
        view = staff_card(guild, SimpleNamespace(display_name="Caller"), tiers, "vi", presence_available=False)
        self.assertIsInstance(view, discord.ui.LayoutView)
        data = str(view.to_components())
        self.assertIn("71 thành viên khác", data)
        self.assertLess(len(data), 3800)
        self.assertNotIn("Thumbnail", data)

    async def test_command_aliases_and_no_ping(self):
        bot = Moonys(Settings("offline", "m!", "", "test", Path(":memory:"), None))
        await bot.__aenter__()
        self.addAsyncCleanup(bot.__aexit__, None, None, None)
        with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
            await bot.setup_hook()
        cmd = bot.get_command("staffinfo")
        for alias in ("staff", "stafflist", "bqt", "hdqt", "nhanvien"):
            self.assertIs(bot.get_command(alias), cmd)
        self.assertIsNotNone(bot.tree.get_command("staffinfo"))
        self.assertIsNotNone(bot.tree.get_command("cookie"))
        self.assertLessEqual(len(bot.tree.get_commands()), 100)
        cog = bot.get_cog("Utility")
        ctx = MagicMock()
        ctx.guild = SimpleNamespace(id=1, owner_id=1, members=[member(1, "Owner")], icon=None, name="Guild")
        ctx.author = SimpleNamespace(display_name="Caller")
        with patch("bot.cogs.utility.guild_lang", AsyncMock(return_value="vi")), patch("bot.cogs.utility.ComponentV2Factory.send_v2", AsyncMock()) as send:
            await cmd.callback(cog, ctx)
        self.assertEqual(send.await_args.kwargs["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())
        self.assertIsInstance(send.await_args.args[1], discord.ui.LayoutView)
