from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from bot.cogs.leveling import Leveling
from bot.config import Settings
from bot.database.adapter import open_repository
from bot.database.models import LevelingConfig, UserLevelData
from bot.services.leveling import (
    calculate_level_progress,
    eligible_voice_members,
    multiplier,
    safe_reward_role,
    total_for_level,
    xp_for_next_level,
)
from bot.ui.leveling_v2 import LeaderboardView, LevelConfigView
from bot.ui.v2_factory import extract_v2_text


class LevelingSystemTests(unittest.IsolatedAsyncioTestCase):
    def test_level_curve_and_booster_multiplier(self) -> None:
        self.assertEqual([xp_for_next_level(n) for n in (0, 1, 10)], [100, 155, 1100])
        for level in range(120):
            total = total_for_level(level)
            self.assertEqual(calculate_level_progress(total), (level, 0, xp_for_next_level(level)))
            self.assertEqual(calculate_level_progress(total + xp_for_next_level(level) - 1),
                             (level, xp_for_next_level(level) - 1, xp_for_next_level(level)))
        self.assertEqual(calculate_level_progress(-10), (0, 0, 100))
        member = SimpleNamespace(roles=[SimpleNamespace(id=3)], premium_since=object())
        cfg = LevelingConfig(1, booster_xp_multiplier=1.5, xp_multiplier_roles={3: 2.0})
        self.assertEqual(multiplier(cfg, member), 2.0)
        cfg.xp_multiplier_roles[3] = 1.2
        self.assertEqual(multiplier(cfg, member), 1.5)
        cfg.booster_xp_multiplier = float("nan")
        self.assertEqual(multiplier(cfg, member), 1.2)

    def test_role_guard_blocks_elevated_managed_and_system_roles(self) -> None:
        guild = MagicMock(spec=discord.Guild, id=1)
        role = MagicMock(spec=discord.Role)
        role.guild = guild
        role.is_default.return_value = False
        role.managed, role.tags = False, None
        role.__lt__.return_value = True
        role.permissions = SimpleNamespace(administrator=False)
        self.assertTrue(safe_reward_role(role, guild))
        for permission in ("administrator", "manage_roles", "manage_messages", "manage_channels", "ban_members"):
            role.permissions = SimpleNamespace(**{permission: True})
            self.assertFalse(safe_reward_role(role, guild), permission)
        role.permissions = SimpleNamespace(administrator=False)
        role.managed = True
        self.assertFalse(safe_reward_role(role, guild))
        role.managed, role.tags = False, object()
        self.assertFalse(safe_reward_role(role, guild))
        role.tags = None
        role.__lt__.return_value = False
        self.assertFalse(safe_reward_role(role, guild))

    def test_voice_presence_counts_humans_but_not_muted_recipients(self) -> None:
        def member(bot=False, muted=False):
            return SimpleNamespace(bot=bot, roles=[], voice=SimpleNamespace(self_mute=muted, self_deaf=False, mute=False, deaf=False))
        cfg = LevelingConfig(1)
        guild = SimpleNamespace(afk_channel=None)
        channel = SimpleNamespace(id=2, members=[member(), member(bot=True)])
        self.assertEqual(eligible_voice_members(channel, guild, cfg), [])
        channel.members.append(member(muted=True))
        self.assertEqual(len(eligible_voice_members(channel, guild, cfg)), 1)
        cfg.ignored_channel_ids = [2]
        self.assertEqual(eligible_voice_members(channel, guild, cfg), [])

    async def test_layouts_and_caller_rank(self) -> None:
        guild = MagicMock(spec=discord.Guild, id=1, owner_id=1)
        guild.get_member.return_value = None
        cfg = LevelingConfig(1, role_rewards={5: 9})
        view = LevelConfigView(SimpleNamespace(), guild, 1, cfg)
        self.assertLessEqual(view.total_children_count, 40)
        self.assertIn("Cấp 5", extract_v2_text(view))
        rows = [{"id": i, "level": 3, "xp": 400, "voice_minutes": 90} for i in range(1, 24)]
        board = LeaderboardView(12, guild, rows, page=2)
        self.assertIn("#12", extract_v2_text(board))
        self.assertIn("1.5h", extract_v2_text(board))
        self.assertLessEqual(board.total_children_count, 40)

    def test_locale_keys_and_placeholders_match(self) -> None:
        root = Path(__file__).resolve().parents[1] / "bot" / "locales"
        vi = json.loads((root / "vi.json").read_text(encoding="utf-8"))
        en = json.loads((root / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(vi), set(en))
        pattern = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)")
        for key in vi:
            self.assertEqual(set(pattern.findall(vi[key])), set(pattern.findall(en[key])), key)


class LevelingFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        settings = Settings("offline", "m!", "", "test", Path(self.temp.name) / "level.db", None)
        self.repo = await open_repository(settings)
        self.addAsyncCleanup(self.repo.close)
        self.guild = MagicMock(spec=discord.Guild, id=1, owner_id=3)
        self.member = MagicMock(spec=discord.Member, id=2, display_name="Moon")
        self.member.guild, self.member.roles = self.guild, []
        self.member.premium_since = None
        self.member.display_avatar = SimpleNamespace(url="https://cdn.discordapp.com/a.png", read=AsyncMock(return_value=b""))
        self.member.status = discord.Status.online
        self.ctx = MagicMock(spec=commands.Context)
        self.ctx.guild, self.ctx.author = self.guild, self.member
        self.ctx.send = AsyncMock()
        self.cog = Leveling(SimpleNamespace(db=self.repo))

    async def test_admin_set_add_reset_recalculates_level(self) -> None:
        await self.cog.leveladmin.callback(self.cog, self.ctx, "set", self.member, 255)
        data = await self.repo.get(UserLevelData, self.guild.id, self.member.id)
        self.assertEqual((data.xp, data.level), (255, 2))
        await self.cog.leveladmin.callback(self.cog, self.ctx, "add", self.member, 20)
        data = await self.repo.get(UserLevelData, self.guild.id, self.member.id)
        self.assertEqual((data.xp, data.level), (275, 2))
        await self.cog.leveladmin.callback(self.cog, self.ctx, "reset", self.member)
        data = await self.repo.get(UserLevelData, self.guild.id, self.member.id)
        self.assertEqual((data.xp, data.level), (0, 0))
        await self.cog.leveladmin.callback(self.cog, self.ctx, "set", self.member, -1)
        self.assertEqual((await self.repo.get(UserLevelData, self.guild.id, self.member.id)).xp, 0)

    async def test_rank_png_failure_uses_v2_fallback(self) -> None:
        with patch.dict(self.cog.rank.callback.__globals__, {"render_rank_card": MagicMock(side_effect=RuntimeError("font"))}), self.assertLogs("bot.cogs.leveling", "ERROR"):
            await self.cog.rank.callback(self.cog, self.ctx, self.member)
        kwargs = self.ctx.send.await_args.kwargs
        self.assertNotIn("files", kwargs)
        self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
        self.assertIn("◈" + "▱" * 15, extract_v2_text(kwargs["view"]))
        self.assertNotIn("content", kwargs)


if __name__ == "__main__":
    unittest.main()
