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
from bot.config import ALLOWED_GUILD_ID, DEFAULT_LEVEL_UP_CHANNEL_ID, Settings
from bot.database.adapter import open_repository
from bot.database.models import LevelingConfig, UserLevelData
from bot.main import Moonys
from bot.services.leveling import (
    calculate_level_progress,
    eligible_voice_members,
    multiplier,
    safe_reward_role,
    total_for_level,
    xp_for_next_level,
)
from bot.ui.leveling_v2 import (
    LeaderboardView,
    LevelChannelSelect,
    LevelConfigView,
    LevelResetChannelButton,
)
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
        self.assertEqual(cfg.level_up_channel_id, DEFAULT_LEVEL_UP_CHANNEL_ID)
        view = LevelConfigView(SimpleNamespace(), guild, 1, cfg)
        self.assertLessEqual(view.total_children_count, 40)
        rendered = extract_v2_text(view)
        self.assertIn("Cấp 5", rendered)
        self.assertIn(f"<#{DEFAULT_LEVEL_UP_CHANNEL_ID}>", rendered)
        self.assertNotIn("Kênh hiện tại", rendered)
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

    async def test_default_level_up_channel_and_startup_enforcement(self) -> None:
        fresh = LevelingConfig(ALLOWED_GUILD_ID)
        self.assertEqual(fresh.level_up_channel_id, 1576965922059718727)

        bot = Moonys(
            Settings(
                "offline",
                "m!",
                "",
                "test",
                Path(self.temp.name) / "startup_level.db",
                None,
            )
        )
        async with bot:
            with patch.object(bot.tree, "sync", AsyncMock(return_value=[])):
                await bot.setup_hook()
            stored = await bot.db.get(LevelingConfig, ALLOWED_GUILD_ID)
            self.assertEqual(stored.level_up_channel_id, 1576965922059718727)

            # Even if a legacy DB record had level_up_channel_id=None, startup & adapter normalize it
            async def _write_legacy_null(tx: object) -> None:
                await tx._put_raw(LevelingConfig(ALLOWED_GUILD_ID, level_up_channel_id=None))  # type: ignore[attr-defined]

            await bot.db.mutate(ALLOWED_GUILD_ID, (0,), _write_legacy_null)
            await bot._ensure_default_level_up_channel(ALLOWED_GUILD_ID)
            reloaded = await bot.db.get(LevelingConfig, ALLOWED_GUILD_ID)
            self.assertEqual(reloaded.level_up_channel_id, 1576965922059718727)

    async def test_chat_and_voice_level_up_locked_to_1576965922059718727(self) -> None:
        guild = MagicMock(spec=discord.Guild, id=ALLOWED_GUILD_ID, owner_id=3)
        guild.me = MagicMock(spec=discord.Member, id=500, bot=True)

        target_channel = MagicMock(spec=discord.TextChannel, id=DEFAULT_LEVEL_UP_CHANNEL_ID)
        target_channel.permissions_for.return_value = discord.Permissions(
            view_channel=True, send_messages=True
        )
        target_channel.send = AsyncMock()

        chat_channel = MagicMock(spec=discord.TextChannel, id=999999)
        chat_channel.send = AsyncMock()

        guild.get_channel.side_effect = lambda cid: (
            target_channel if cid == DEFAULT_LEVEL_UP_CHANNEL_ID else None
        )
        guild.fetch_channel = AsyncMock(return_value=None)

        member = MagicMock(spec=discord.Member, id=42, bot=False, display_name="Mooner")
        member.mention = "<@42>"
        member.guild = guild
        member.roles = []
        member.premium_since = None
        member.display_avatar = SimpleNamespace(url="https://cdn.discordapp.com/a.png")
        member.add_roles = AsyncMock()
        member.remove_roles = AsyncMock()

        settings = Settings("offline", "m!", "", "test", Path(self.temp.name) / "lock.db", None)
        bot = SimpleNamespace(
            db=self.repo,
            settings=settings,
            get_context=AsyncMock(return_value=SimpleNamespace(valid=False)),
        )
        cog = Leveling(bot)

        cfg = LevelingConfig(
            ALLOWED_GUILD_ID,
            xp_per_message_min=150,
            xp_per_message_max=150,
            message_cooldown_seconds=0,
        )
        await self.repo.save(cfg)

        # 1) Chat XP level-up via on_message -> strictly sent to 1576965922059718727, NEVER chat_channel
        msg = MagicMock(spec=discord.Message)
        msg.guild = guild
        msg.author = member
        msg.channel = chat_channel
        msg.type = discord.MessageType.default
        msg.content = "hello moonys chat xp"
        await cog.on_message(msg)

        chat_channel.send.assert_not_awaited()
        target_channel.send.assert_awaited_once()
        send_kwargs = target_channel.send.await_args.kwargs
        self.assertIsInstance(send_kwargs["view"], discord.ui.LayoutView)
        self.assertIn("<@42>", extract_v2_text(send_kwargs["view"]))
        self.assertTrue(send_kwargs["allowed_mentions"].users)
        self.assertFalse(send_kwargs["allowed_mentions"].roles)
        self.assertFalse(send_kwargs["allowed_mentions"].everyone)

        # 2) Voice XP level-up (also testing fetch_channel fallback when uncached) -> strictly 1576965922059718727
        target_channel.send.reset_mock()
        guild.get_channel.side_effect = lambda _cid: None
        guild.fetch_channel = AsyncMock(return_value=target_channel)

        await cog.award(member, cfg, 250, voice=True, now=10_000.0)
        chat_channel.send.assert_not_awaited()
        target_channel.send.assert_awaited_once()
        self.assertIn("<@42>", extract_v2_text(target_channel.send.await_args.kwargs["view"]))

    async def test_unavailable_level_up_channel_skips_announcement_without_leaking(
        self,
    ) -> None:
        guild = MagicMock(spec=discord.Guild, id=ALLOWED_GUILD_ID, owner_id=3)
        guild.me = MagicMock(spec=discord.Member, id=500, bot=True)

        reward_role = MagicMock(spec=discord.Role, id=777)
        reward_role.guild = guild
        reward_role.mention = "<@&777>"
        reward_role.is_default.return_value = False
        reward_role.managed = False
        reward_role.tags = None
        reward_role.permissions = SimpleNamespace(administrator=False)
        reward_role.__lt__.return_value = True
        guild.get_role.side_effect = lambda rid: reward_role if rid == 777 else None

        chat_channel = MagicMock(spec=discord.TextChannel, id=888888)
        chat_channel.send = AsyncMock()

        # Channel 1576965922059718727 unavailable (not in cache, fetch_channel raises NotFound)
        guild.get_channel.return_value = None
        guild.fetch_channel = AsyncMock(
            side_effect=discord.NotFound(MagicMock(status=404, reason="Not Found"), "missing")
        )

        member = MagicMock(spec=discord.Member, id=55, bot=False, display_name="NoLeak")
        member.mention = "<@55>"
        member.guild = guild
        member.roles = []
        member.premium_since = None
        member.add_roles = AsyncMock()
        member.remove_roles = AsyncMock()

        settings = Settings("offline", "m!", "", "test", Path(self.temp.name) / "noleak.db", None)
        bot = SimpleNamespace(
            db=self.repo,
            settings=settings,
            get_context=AsyncMock(return_value=SimpleNamespace(valid=False)),
        )
        cog = Leveling(bot)

        cfg = LevelingConfig(
            ALLOWED_GUILD_ID,
            xp_per_message_min=200,
            xp_per_message_max=200,
            message_cooldown_seconds=0,
            role_rewards={1: 777},
        )
        await self.repo.save(cfg)

        msg = MagicMock(spec=discord.Message)
        msg.guild = guild
        msg.author = member
        msg.channel = chat_channel
        msg.type = discord.MessageType.default
        msg.content = "level up while channel missing"
        await cog.on_message(msg)

        # Zero messages leaked into message.channel, yet XP/level & role reward still applied!
        chat_channel.send.assert_not_awaited()
        data = await self.repo.get(UserLevelData, ALLOWED_GUILD_ID, 55)
        self.assertGreaterEqual(data.level, 1)
        self.assertEqual(data.xp, 200)
        member.add_roles.assert_awaited_once_with(reward_role, reason="Moonys leveling reward")

    async def test_levelconfig_reset_never_sets_channel_to_none(self) -> None:
        settings = Settings("offline", "m!", "", "test", Path(self.temp.name) / "cfg.db", None)
        bot = SimpleNamespace(db=self.repo, settings=settings)
        guild = MagicMock(spec=discord.Guild, id=ALLOWED_GUILD_ID, owner_id=1)

        custom_cfg = LevelingConfig(ALLOWED_GUILD_ID, level_up_channel_id=123456789)
        await self.repo.save(custom_cfg)
        view = LevelConfigView(bot, guild, 1, custom_cfg)

        inter = MagicMock(spec=discord.Interaction)
        inter.response.edit_message = AsyncMock()

        reset_btn = next(
            item
            for item in view.walk_children()
            if isinstance(item, LevelResetChannelButton)
        )
        await reset_btn.callback(inter)
        self.assertEqual(view.config.level_up_channel_id, DEFAULT_LEVEL_UP_CHANNEL_ID)
        self.assertIn(f"<#{DEFAULT_LEVEL_UP_CHANNEL_ID}>", extract_v2_text(view))

        # Clearing the channel select also restores 1576965922059718727 (never None)
        ch_select = next(
            item
            for item in view.walk_children()
            if isinstance(item, LevelChannelSelect) and not item.ignored
        )
        ch_select._values = []
        await ch_select.callback(inter)
        self.assertEqual(view.config.level_up_channel_id, DEFAULT_LEVEL_UP_CHANNEL_ID)


if __name__ == "__main__":
    unittest.main()
