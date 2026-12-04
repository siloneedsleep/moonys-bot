from __future__ import annotations

import json
import random
import re
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from PIL import Image

from bot.cogs.giveaway import resolve_giveaway_preset
from bot.cogs.help import CORE_CATEGORIES, can_view_command, discover_commands
from bot.cogs.winter import (
    GIFTBOX_COOLDOWN_SECONDS,
    GIFTBOX_STREAK_RESET_SECONDS,
    SNOWBALL_COOLDOWN_SECONDS,
    Winter,
)
from bot.config import Settings
from bot.database.adapter import open_repository
from bot.database.models import (
    GuildConfig,
    UserEconomy,
    UserLevelData,
    UserWinterData,
    built_in_giveaway_presets,
)
from bot.main import Moonys
from bot.ui.v2_factory import ComponentV2Factory, V2Palette, extract_v2_text
from bot.ui.winter_v2 import (
    WinterConfigView,
    WinterHubView,
    WinterLeaderboardView,
    snowman_level_for_snowflakes,
)
from bot.utils.discord_io import Problem, RankDenied
from bot.utils.embed_factory import EmbedFactory, Tone
from bot.utils.rank_card import render_rank_card

PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


class _FixedRandom(random.Random):
    def __init__(self, floats: list[float], ints: list[int] | None = None, choices: list[str] | None = None) -> None:
        super().__init__(0)
        self._floats = list(floats)
        self._ints = list(ints or [])
        self._choices = list(choices or [])

    def random(self) -> float:
        return self._floats.pop(0) if self._floats else 0.1

    def randint(self, a: int, b: int) -> int:
        if self._ints:
            return self._ints.pop(0)
        return a

    def choice(self, seq):  # type: ignore[override]
        if self._choices:
            return self._choices.pop(0)
        return seq[0]


class WinterUnitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "winter.db"
        self.settings = Settings(
            "offline", "m!", "", "test", self.db_path, None, owner_id=1234
        )
        self.bot = Moonys(self.settings)
        await self.bot.__aenter__()
        self.addAsyncCleanup(self.bot.__aexit__, None, None, None)
        with patch.object(self.bot.tree, "sync", AsyncMock(return_value=[])):
            await self.bot.setup_hook()
        self.bot.is_owner = AsyncMock(return_value=False)

        self.guild = MagicMock(spec=discord.Guild, id=100, owner_id=909, icon=None)
        self.guild.name = "Moonys Winter Guild"
        self.announce_channel = MagicMock(spec=discord.TextChannel, id=205)
        self.announce_channel.send = AsyncMock()
        self.fallback_channel = MagicMock(spec=discord.TextChannel, id=201)
        self.fallback_channel.send = AsyncMock()
        self.guild.get_channel.side_effect = lambda cid: (
            self.announce_channel
            if cid == 205
            else self.fallback_channel
            if cid == 201
            else None
        )

        self.cog = self.bot.cog(Winter)

    def _member(self, uid: int, name: str = "User", *, bot: bool = False) -> MagicMock:
        m = MagicMock(spec=discord.Member, id=uid, bot=bot, guild=self.guild)
        m.display_name = name
        m.mention = f"<@{uid}>"
        m.display_avatar = MagicMock(url=f"https://cdn.example.com/{uid}.png")
        return m

    async def test_sqlite_winter_crud_roundtrip_and_reset(self) -> None:
        repo = await open_repository(self.settings)
        try:
            cfg = await repo.get_winter_config(100)
            self.assertTrue(cfg.enabled)
            self.assertTrue(cfg.winter_theme_enabled)
            self.assertEqual(cfg.snowman_level, 1)

            updated = await repo.update_winter_config(
                100,
                enabled=False,
                winter_theme_enabled=False,
                announcement_channel_id=205,
                snowman_snowflakes=260,
                snowman_level=3,
            )
            self.assertFalse(updated.enabled)
            self.assertFalse(updated.winter_theme_enabled)
            self.assertEqual(updated.announcement_channel_id, 205)
            self.assertEqual(updated.snowman_snowflakes, 260)
            self.assertEqual(updated.snowman_level, 3)

            user_data = UserWinterData(
                guild_id=100,
                id=42,
                snowflakes=88,
                snowflakes_donated=120,
                snowballs_thrown=10,
                snowballs_hit=7,
                snowballs_received=3,
                giftbox_streak=4,
                last_giftbox_at=12345.0,
            )
            await repo.upsert_user_winter_data(user_data)
            reloaded_user = await repo.get_user_winter_data(100, 42)
            self.assertEqual(reloaded_user.snowflakes, 88)
            self.assertEqual(reloaded_user.snowflakes_donated, 120)
            self.assertEqual(reloaded_user.snowballs_hit, 7)
            self.assertEqual(reloaded_user.giftbox_streak, 4)
            self.assertEqual(reloaded_user.last_giftbox_at, 12345.0)
            self.assertEqual(len(await repo.list_user_winter_data(100)), 1)

            reset_cfg = await repo.reset_winter_season(100)
            self.assertEqual(reset_cfg.snowman_snowflakes, 0)
            self.assertEqual(reset_cfg.snowman_level, 1)
            self.assertEqual(await repo.list_user_winter_data(100), [])
        finally:
            await repo.close()

    async def test_giftbox_cooldown_streak_and_atomic_payout(self) -> None:
        now = 1_700_000_000.0
        self.cog.clock = lambda: now
        # Day 1: roll chest (0.90 >= 0.85) -> base 1800..2500 MC, 100 flakes, 150 XP, shield
        self.cog.rng = _FixedRandom([0.90], [2000], ["shield"])
        res1 = await self.cog.claim_giftbox_for_user(self.guild, 42)
        self.assertEqual(res1.tier_key, "chest")
        self.assertEqual(res1.streak, 1)
        self.assertEqual(res1.bonus_pct, 0)
        self.assertEqual(res1.coins, 2000)
        self.assertEqual(res1.snowflakes, 100)
        self.assertEqual(res1.xp, 150)
        self.assertEqual(res1.bonus_item, "shield")

        wallet = await self.bot.db.get(UserEconomy, 100, 42)
        self.assertEqual(wallet.wallet, 2000)
        self.assertEqual(wallet.inventory.get("shield"), 1)
        lvl = await self.bot.db.get(UserLevelData, 100, 42)
        self.assertEqual(lvl.xp, 150)

        # Within 20h -> cooldown error
        now += 3600.0
        with self.assertRaises(Problem) as cd_err:
            await self.cog.claim_giftbox_for_user(self.guild, 42)
        self.assertEqual(cd_err.exception.key, "winter.err.giftbox_cooldown")

        # After 21h (< 48h) -> streak increments to 2 (+5% bonus), roll pouch (0.10)
        now += GIFTBOX_COOLDOWN_SECONDS
        self.cog.rng = _FixedRandom([0.10], [400, 20])
        res2 = await self.cog.claim_giftbox_for_user(self.guild, 42)
        self.assertEqual(res2.tier_key, "pouch")
        self.assertEqual(res2.streak, 2)
        self.assertEqual(res2.bonus_pct, 5)
        self.assertEqual(res2.coins, 420)
        self.assertEqual(res2.snowflakes, 21)

        # After >48h -> streak resets to 1
        now += GIFTBOX_STREAK_RESET_SECONDS + 100.0
        self.cog.rng = _FixedRandom([0.60], [1000, 50])
        res3 = await self.cog.claim_giftbox_for_user(self.guild, 42)
        self.assertEqual(res3.tier_key, "frost")
        self.assertEqual(res3.streak, 1)
        self.assertEqual(res3.xp, 60)

    async def test_snowball_target_validation_cooldown_and_outcomes(self) -> None:
        attacker = self._member(11, "Alice")
        bot_target = self._member(12, "Bot", bot=True)
        target = self._member(22, "Bob")

        with self.assertRaises(Problem) as self_err:
            await self.cog.throw_snowball_at_member(self.guild, 11, attacker)
        self.assertEqual(self_err.exception.key, "winter.err.snowball_target")

        with self.assertRaises(Problem) as bot_err:
            await self.cog.throw_snowball_at_member(self.guild, 11, bot_target)
        self.assertEqual(bot_err.exception.key, "winter.err.snowball_target")

        now = 5000.0
        self.cog.clock = lambda: now
        # Crit outcome (0.70 in [0.65, 0.80))
        self.cog.rng = _FixedRandom([0.70], [150])
        crit = await self.cog.throw_snowball_at_member(self.guild, 11, target)
        self.assertEqual(crit.outcome, "crit")
        self.assertEqual(crit.coins, 150)
        self.assertEqual(crit.snowflakes, 20)
        self.assertEqual(crit.xp, 35)
        self.assertEqual(crit.hits, 1)
        self.assertEqual(crit.target_received, 1)

        # Immediate repeat -> 30s cooldown
        now += 10.0
        with self.assertRaises(Problem) as cd_err:
            await self.cog.throw_snowball_at_member(self.guild, 11, target)
        self.assertEqual(cd_err.exception.key, "winter.err.snowball_cooldown")

        # After 30s -> Miss outcome (0.90 >= 0.80)
        now += SNOWBALL_COOLDOWN_SECONDS
        self.cog.rng = _FixedRandom([0.90])
        miss = await self.cog.throw_snowball_at_member(self.guild, 11, target)
        self.assertEqual(miss.outcome, "miss")
        self.assertEqual(miss.coins, 0)
        self.assertEqual(miss.snowflakes, 0)
        self.assertEqual(miss.thrown, 2)
        self.assertEqual(miss.hits, 1)
        self.assertEqual(miss.target_received, 1)

    async def test_snowman_donation_milestone_and_insufficient_balance(self) -> None:
        builder = self._member(33, "Builder")
        await self.bot.db.update_winter_config(100, announcement_channel_id=205)
        await self.bot.db.upsert_user_winter_data(
            UserWinterData(guild_id=100, id=33, snowflakes=120)
        )

        # Insufficient snowflakes rejected
        with self.assertRaises(Problem) as low_err:
            await self.cog.donate_to_snowman(self.guild, builder, amount=200)
        self.assertEqual(low_err.exception.key, "winter.err.not_enough_snowflakes")

        # Donate 105 snowflakes -> crosses Level 1 -> Level 2 (threshold 100), awards 210 MC & 105 XP
        res = await self.cog.donate_to_snowman(
            self.guild, builder, amount=105, fallback_channel=self.fallback_channel
        )
        self.assertEqual(res.donated, 105)
        self.assertEqual(res.coins, 210)
        self.assertEqual(res.xp, 105)
        self.assertEqual(res.old_level, 1)
        self.assertEqual(res.new_level, 2)
        self.assertEqual(res.remaining_snowflakes, 15)
        self.assertEqual(snowman_level_for_snowflakes(5000), 10)

        self.announce_channel.send.assert_awaited_once()
        milestone_view = self.announce_channel.send.await_args.kwargs["view"]
        self.assertIn("CẤP 2", extract_v2_text(milestone_view))

    async def test_views_giveaway_preset_and_help_registration(self) -> None:
        # Palette & Giveaway preset
        self.assertEqual(V2Palette.WINTER.value, 0x74C0FC)
        self.assertEqual(ComponentV2Factory.WINTER, 0x74C0FC)
        self.assertEqual(Tone.WINTER.value, 0x74C0FC)
        self.assertEqual(EmbedFactory.WINTER, 0x74C0FC)

        presets = built_in_giveaway_presets()
        self.assertIn("winter", presets)
        self.assertEqual(presets["winter"].embed_color, "#74C0FC")
        cfg = GuildConfig(100)
        name, tpl = resolve_giveaway_preset(cfg, "vi", "winter", strict=True)
        self.assertEqual(name, "winter")
        self.assertIn("WINTER GIVEAWAY", tpl.title_active)

        # Hub, Leaderboard, Config views
        w_cfg = await self.bot.db.get_winter_config(100)
        u_data = UserWinterData(guild_id=100, id=1234, snowflakes=25, snowflakes_donated=50, snowballs_hit=4, snowballs_thrown=5)
        hub = WinterHubView(self.cog, self.guild, 1234, w_cfg, u_data)
        self.assertIn("WINTER WONDERLAND HUB", extract_v2_text(hub))

        board = WinterLeaderboardView(self.cog, self.guild, 1234, [u_data])
        self.assertIn("50", extract_v2_text(board))

        cfg_view = WinterConfigView(self.cog, self.guild, 909, w_cfg)
        self.assertIn("CẤU HÌNH SỰ KIỆN MÙA ĐÔNG", extract_v2_text(cfg_view))

        # Non-owner denied on /winterconfig
        ctx_regular = MagicMock()
        ctx_regular.guild = self.guild
        ctx_regular.author = self._member(555, "Normal")
        with self.assertRaises(RankDenied):
            await self.cog.winterconfig.callback(self.cog, ctx_regular)

        # Help category & command discovery
        self.assertIn("winter", {c.key for c in CORE_CATEGORIES})
        discovered = discover_commands(self.bot)
        winter_group = self.bot.tree.get_command("winter")
        self.assertIsNotNone(winter_group)
        assert winter_group is not None
        self.assertEqual(
            {sub.name for sub in winter_group.commands},
            {"hub", "giftbox", "snowball", "snowman", "shop", "santa", "top", "config"},
        )
        for cmd_name in (
            "winter",
            "giftbox",
            "snowball",
            "snowman",
            "wintershop",
            "secretsanta",
            "wintertop",
            "winterconfig",
        ):
            self.assertIn(cmd_name, discovered)
            self.assertTrue(discovered[cmd_name].has_slash)
            self.assertIsNotNone(self.bot.get_command(cmd_name))
        self.assertLessEqual(len(self.bot.tree.get_commands()), 100)
        self.assertFalse(
            await can_view_command(self.bot, discovered["winterconfig"], self._member(555))
        )
        self.assertTrue(
            await can_view_command(self.bot, discovered["winterconfig"], self._member(909))
        )

    def test_winter_rank_card_png_rendering_in_ram(self) -> None:
        avatar_buf = BytesIO()
        Image.new("RGB", (128, 128), "#ff8800").save(avatar_buf, format="PNG")
        avatar_bytes = avatar_buf.getvalue()

        normal_png = render_rank_card(
            "SnowTester", avatar_bytes, 1, 12, 350, 700, 420, 180, "#C8B6FF",
            status="online", lang="vi", winter_theme=False,
        )
        winter_png = render_rank_card(
            "SnowTester", avatar_bytes, 1, 12, 350, 700, 420, 180, "#C8B6FF",
            status="online", lang="vi", winter_theme=True,
        )
        self.assertTrue(normal_png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(winter_png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertNotEqual(normal_png, winter_png)
        with Image.open(BytesIO(winter_png)) as img:
            self.assertEqual(img.size, (934, 282))

    def test_locale_key_and_placeholder_parity(self) -> None:
        vi = json.loads(Path("bot/locales/vi.json").read_text(encoding="utf-8"))
        en = json.loads(Path("bot/locales/en.json").read_text(encoding="utf-8"))
        self.assertEqual(set(vi.keys()), set(en.keys()))
        winter_keys = [k for k in vi if k.startswith(("winter.", "help.cat.winter.", "help.cmd.winter")) or k in {"help.cmd.giftbox", "help.cmd.snowball", "help.cmd.snowman"}]
        self.assertGreaterEqual(len(winter_keys), 45)
        for key in winter_keys:
            self.assertEqual(
                set(PLACEHOLDER_RE.findall(vi[key])),
                set(PLACEHOLDER_RE.findall(en[key])),
                f"Placeholder mismatch on {key}",
            )


if __name__ == "__main__":
    unittest.main()
